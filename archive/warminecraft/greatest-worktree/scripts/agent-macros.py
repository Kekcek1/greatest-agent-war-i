#!/usr/bin/env python3
"""MCP-прокси с безопасными макросами для агентов Horizon.

Схема:
    pi --stdio--> scripts/agent-macros.py --stdio--> horizon-ctl --socket <sock> mcp

Прокси:
- запускает дочерний `horizon-ctl --socket <sock> mcp` (никакого shell, только argv);
- пропускает `initialize`/`tools/list`/`tools/call` и прочие JSON-RPC методы;
- в `tools/list` оставляет только инструменты из ALLOWED_TOOLS (как в agent-loop.py);
- с `--allow-macros` добавляет макросы `macro_chop_tree`, `macro_craft`,
  `macro_make_basic_tools`, `macro_travel` которые сами вызывают только разрешённые инструменты того же
  MCP-сервера (find_block/goto/look_at/break/collect/inventory/state/chat/events/messages);
- отклоняет любой инструмент вне allowlist (и макросы без флага) ошибкой -32602;
- ограничивает время каждого вызова и макроса, корректно завершает дочерний процесс;
- с `--macro-radius` (24), `--danger-health` (8.0), `--danger-radius` (8) ограничивает
  радиус поиска/движения макросов и прерывает макрос (`aborted:"danger"`) при смерти,
  низком здоровье или враждебных мобах рядом (проверки `state`/`entities` до старта и
  между шагами; только allowlist-инструменты);
- с `--trace-file PATH` (или `AW_TRACE_FILE`) пишет JSONL-трассу таймингов каждого
  downstream `tools/call` (включая шаги макросов): `{"ts":unix_ms,"tool":...,"ms":...,
  "ok":bool,"agent":AgentNN|null}`; только метаданные, без аргументов/ответов, stdout
  остаётся чистым JSON-RPC; ошибка открытия/записи файла — только warning в stderr.

Отдельный режим для отладки/интеграции без MCP-клиента:
    python scripts/agent-macros.py --socket <sock> --ctl <horizon-ctl> \
        --json '{"macro":"macro_craft","arguments":{"item":"stick","count":2}}'

Тесты (stdlib, фейковый horizon-ctl как .py):
    python scripts/agent-macros.py --self-test

Файл `.py` в `--ctl` запускается через sys.executable (для тестового фейка); обычный
`horizon-ctl` запускается напрямую.
"""
from __future__ import annotations

import argparse
import ast
import json
import math
import os
import queue
import re
import subprocess
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

import agent_safety as safety

# Точная копия ALLOWED_TOOLS из scripts/agent-loop.py (тест проверяет равенство).
ALLOWED_TOOLS = [
    "state", "inventory", "entities", "find_block", "block", "looking_at",
    "messages", "events", "goto", "look_at", "break", "place", "interact",
    "use_item", "select", "attack", "hunt", "collect", "drop", "respawn",
    "stop", "chat", "wait", "wait_for", "close",
]

MACRO_TOOL_NAMES = ("macro_chop_tree", "macro_craft", "macro_make_basic_tools", "macro_travel", "macro_dig_stairs")

DEFAULT_CTL = Path(__file__).resolve().parent.parent / "tmp/horizon-bin/client/horizon-ctl"
DEFAULT_TIMEOUT_S = 90.0
DEFAULT_MACRO_BUDGET_S = 75.0
DEFAULT_CRAFT_WAIT_S = 6.0
DEFAULT_MACRO_RADIUS = 24.0
DEFAULT_DANGER_HEALTH = 8.0
DEFAULT_DANGER_RADIUS = 8.0
FAILED_TARGET_TTL_S = 90.0
FAILED_TARGET_RETRY_S = 8.0
# Короткие таймауты для ручных шагов: не даём одному goto/place/break
# блокировать ход 90 секунд (агент «стоит на месте» в овраге/пещере).
TOOL_TIMEOUT_CAPS = {
    "state": 8.0,
    "inventory": 8.0,
    "entities": 8.0,
    "messages": 8.0,
    "events": 8.0,
    "find_block": 8.0,
    "block": 8.0,
    "looking_at": 8.0,
    "wait": 15.0,
    "goto": 12.0,
    "look_at": 5.0,
    "interact": 10.0,
    "place": 10.0,
    "break": 10.0,
    "collect": 8.0,
    "select": 5.0,
    "use_item": 8.0,
    "attack": 10.0,
    "hunt": 12.0,
    "drop": 5.0,
    "chat": 8.0,
    "respawn": 8.0,
    "stop": 1.5,
    "wait_for": 6.0,
}
ACTION_SECONDS = {"goto": 3.0, "hunt": 2.0, "break": 4.0}

# Базовые имена враждебных мобов (type из entities без namespace). Игроки/пассивные/дропы
# сюда не входят: entities отдаёт их с kind=item/orb или type=minecraft:player.
HOSTILE_TYPES = frozenset({
    "zombie", "zombie_villager", "husk", "drowned", "skeleton", "stray", "bogged",
    "wither_skeleton", "creeper", "spider", "cave_spider", "witch", "slime", "magma_cube",
    "enderman", "blaze", "ghast", "piglin", "piglin_brute", "zombified_piglin", "hoglin",
    "zoglin", "phantom", "guardian", "elder_guardian", "silverfish", "endermite", "vex",
    "vindicator", "evoker", "pillager", "ravager", "illusioner", "shulker", "wither",
    "ender_dragon", "warden", "breeze", "creaking",
})

READ_LIMITS = {'state': 2, 'inventory': 2, 'entities': 1, 'messages': 1, 'events': 1,
               'looking_at': 1, 'block': 2, 'find_block': 4}
MAX_CHOP_COUNT = 16
MAX_CRAFT_COUNT = 64
BANNED_CRAFT_ITEMS = {"tnt", "end_crystal", "tnt_minecart"}
ITEM_RE = re.compile(r"^(?:minecraft:)?[a-z0-9_]+$")
# Доступные в оверворлде виды брёвен; первый найденный минимум по distance побеждает.
LOG_CANDIDATES = (
    "oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
    "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log",
)
# Blocks a stair macro may dig without risking a fall/suffocation; ores and logs are left to the model.
DIGGABLE = {
    "dirt", "grass_block", "coarse_dirt", "rooted_dirt", "podzol", "mycelium", "moss_block",
    "stone", "cobblestone", "mossy_cobblestone", "andesite", "diorite", "granite", "tuff",
    "calcite", "deepslate", "cobbled_deepslate", "sandstone", "red_sandstone", "terracotta",
    "stone_bricks", "blackstone", "basalt",
}

VERSION_KEY = "io.modelcontextprotocol/protocolVersion"
CLIENT_CAPABILITIES_KEY = "io.modelcontextprotocol/clientCapabilities"
SERVER_INFO_KEY = "io.modelcontextprotocol/serverInfo"
MODERN = "2026-07-28"


def _macro_tool_def(name: str, description: str, properties: dict, required: Optional[list] = None) -> dict:
    schema: dict[str, Any] = {"type": "object", "properties": properties}
    if required:
        schema["required"] = required
    return {"name": name, "description": description, "inputSchema": schema}


MACRO_TOOL_DEFS = [
    _macro_tool_def(
        "macro_chop_tree",
        "Chop nearby surface logs, never descend for wood. Find a log (optional log_type; otherwise "
        "auto-detect common overworld log kinds), walk to it with goto, look_at, break, "
        "collect drops, repeat. Returns concise JSON {ok, logs_collected, items, ...}. "
        "Aborts with {error, aborted:'danger', danger:{...}} if dead, low health or a hostile "
        "mob is near; movement/find_block are bounded by --macro-radius. Uses only normal agent tools.",
        {
            "count": {"type": "integer", "minimum": 1, "maximum": MAX_CHOP_COUNT, "default": 4,
                      "description": "how many log blocks to chop (default 4)"},
            "log_type": {"type": "string",
                         "description": "block id such as oak_log or birch_log; omit to auto-detect"},
            "radius": {"type": "integer", "minimum": 1, "maximum": 64, "default": 32,
                       "description": "search radius (default 32; capped by --macro-radius, default 24)"},
        },
    ),
    _macro_tool_def(
        "macro_craft",
        "Craft an item through the server-side chat command `!craft <item> [count]` "
        "(2x2 anywhere; 3x3 needs a crafting table within 4 blocks). Waits briefly for the "
        "system `[craft] ...` reply. Aborts with aborted:'danger' if dead/low health/hostile "
        "near before sending the command. Returns concise JSON {ok, reply, crafted?, error?}.",
        {
            "item": {"type": "string", "description": "item id such as wooden_pickaxe, oak_planks, stick"},
            "count": {"type": "integer", "minimum": 1, "maximum": MAX_CRAFT_COUNT, "default": 1,
                      "description": "how many craft repetitions (default 1; gives count x recipe output)"},
        },
        required=["item"],
    ),
    _macro_tool_def(
        "macro_make_basic_tools",
        "Use an existing common workbench only. Craft wooden_pickaxe, then wooden_axe/wooden_sword unless disabled. "
        "Danger is re-checked before each step. 3x3 tools still need a crafting table PLACED "
        "within 4 blocks (this macro does not place it). Returns concise JSON {ok, results, error?}.",
        {
            "include_axe": {"type": "boolean", "default": True, "description": "also craft wooden_axe"},
            "include_sword": {"type": "boolean", "default": True, "description": "also craft wooden_sword"},
        },
    ),
    _macro_tool_def(
        "macro_travel",
        "Walk on foot toward a target over multiple short checked steps (each via goto, using the same terrain guard). "
        "Use for a distant tree/resource instead of clicking goto every 12 blocks: it does not interrupt movement between "
        "steps. Stops on danger/low HP, budget, two path failures or stall; returns JSON {ok, arrived, steps, position, "
        "distance_before, distance_remaining, stopped_reason, error?, errors?}. It does not dig, place or promise arrival.",
        {
            "x": {"type": "number", "description": "target block x coordinate"},
            "y": {"type": "number", "description": "target feet/ground y coordinate"},
            "z": {"type": "number", "description": "target block z coordinate"},
            "near": {"type": "number", "minimum": 0.5, "maximum": 2.5, "default": 1.5,
                     "description": "stop within this horizontal distance of target block centre"},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 24, "default": 12,
                          "description": "maximum goto segments (up to 12 blocks each)"},
        },
        required=["x", "y", "z"],
    ),
    _macro_tool_def(
        "macro_dig_stairs",
        "With a pickaxe in hand, extend ONE connected 1x2 staircase down/forward one block per step "
        "until enough cobblestone is collected (default 3) or max_steps is reached. Each step reads the "
        "target block, breaks it through the action guard, collects nearby drops and walks into the "
        "opened step; refuses sand/gravel/water/bedrock/log obstacles instead of digging blindly. "
        "Checks danger each step and returns partial progress: JSON {ok, steps, blocks, cobblestone_gained, "
        "position, stopped_reason, errors, error?}. Direction is auto from player yaw (east if unknown).",
        {
            "cobble": {"type": "integer", "minimum": 1, "maximum": 16, "default": 3,
                       "description": "stop after gaining this many cobblestone in inventory"},
            "max_steps": {"type": "integer", "minimum": 1, "maximum": 12, "default": 6,
                          "description": "maximum one-block stair steps"},
            "direction": {"type": "string", "enum": ["auto", "north", "south", "east", "west"],
                          "default": "auto", "description": "horizontal direction of the staircase"},
        },
    ),
]


class DownstreamTimeout(Exception):
    pass


class DownstreamError(Exception):
    pass


class MacroValidation(Exception):
    pass


class MacroBudgetExceeded(Exception):
    pass


class DangerAbort(Exception):
    def __init__(self, message: str, details: Optional[dict] = None):
        super().__init__(message)
        self.details = details or {}


def _guarded_target(name: str, arguments: Any) -> Optional[tuple]:
    """Return a stable key for actions that must not blindly repeat a failed target."""
    if not isinstance(arguments, dict):
        return None
    if name in {"goto", "place", "break"}:
        values = tuple(arguments.get(key) for key in ("x", "y", "z"))
        if all(safety.number(value) for value in values):
            return name, *(round(float(value), 3) for value in values)
    if name in {"hunt", "attack"}:
        value = arguments.get("id")
        if safety.number(value):
            return name, int(value)
    if name == "select":
        value = arguments.get("slot")
        if isinstance(value, (str, int)) and not isinstance(value, bool):
            return name, str(value).strip().lower()
    return None


def _reply_error_details(reply: dict) -> tuple[bool, str, str]:
    """Extract tool error state without exposing the complete downstream reply."""
    if not isinstance(reply, dict):
        return True, "invalid downstream reply", "rpc"
    if "error" in reply:
        error = reply.get("error")
        text = error.get("message") if isinstance(error, dict) else str(error)
        return True, str(text or "rpc error"), "rpc"
    result = reply.get("result")
    if not isinstance(result, dict) or not result.get("isError"):
        return False, "", ""
    content = result.get("content")
    text = "tool failed"
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get("text"), str):
                text = block["text"]
                break
    kind = ""
    try:
        data = json.loads(text)
    except (TypeError, ValueError):
        data = None
    if isinstance(data, dict):
        text = str(data.get("error") or data.get("message") or text)
        kind = str(data.get("kind") or data.get("stopped_reason") or "")
    return True, text, kind


class FailedTargetGate:
    """Prevent immediate blind retries of the same failed action target.

    This is deliberately small and process-local: a target may become valid later,
    so entries expire instead of becoming a permanent policy. Connection/busy
    failures get a short retry delay; state/geometry failures get the full TTL.
    """

    def __init__(self, ttl: float = FAILED_TARGET_TTL_S):
        self.ttl = max(1.0, float(ttl))
        self._failed: dict[tuple, tuple[float, str, str]] = {}

    def _prune(self, now: float) -> None:
        for key, (expires, _message, _kind) in list(self._failed.items()):
            if expires <= now:
                self._failed.pop(key, None)

    def before(self, name: str, arguments: Any) -> Optional[dict]:
        key = _guarded_target(name, arguments)
        if key is None:
            return None
        now = time.monotonic()
        self._prune(now)
        item = self._failed.get(key)
        if item is None:
            return None
        expires, message, kind = item
        remaining = max(0.0, expires - now)
        return {
            "ok": False,
            "error": "repeated_failed_target",
            "message": f"do not repeat failed {name} target; choose a new target ({remaining:.0f}s cooldown)",
            "previous_error": message[:240],
            "kind": kind or "state",
        }

    def after(self, name: str, arguments: Any, reply: dict) -> None:
        key = _guarded_target(name, arguments)
        if key is None:
            return
        failed, message, kind = _reply_error_details(reply)
        now = time.monotonic()
        self._prune(now)
        if not failed:
            self._failed.pop(key, None)
            return
        short_kind = kind.lower()
        delay = FAILED_TARGET_RETRY_S if any(word in short_kind or word in message.lower()
                                             for word in ("connection", "busy", "timeout")) else self.ttl
        self._failed[key] = (now + delay, message, kind)


class ToolResult:
    __slots__ = ("ok", "data", "raw", "error", "kind")

    def __init__(self, ok: bool, data: Any = None, raw: str = "", error: str = "", kind: str = ""):
        self.ok = ok
        self.data = data
        self.raw = raw
        self.error = error
        self.kind = kind


class TraceWriter:
    """JSONL-трасса таймингов tools/call: только метаданные, без аргументов и ответов."""

    def __init__(self, path: Optional[str], agent: Optional[str]):
        self._fh: Optional[Any] = None
        self._warned = False
        self.agent = agent
        if not path:
            return
        try:
            target = Path(path)
            target.parent.mkdir(parents=True, exist_ok=True)
            self._fh = open(target, "a", encoding="utf-8", newline="\n")
        except OSError as exc:
            self._warn(f"cannot open trace file {path}: {exc}")

    def _warn(self, message: str) -> None:
        if not self._warned:
            self._warned = True
            try:
                print(f"agent-macros: {message}", file=sys.stderr)
            except Exception:
                pass

    def write(self, tool: str, started_perf: float, ok: bool) -> None:
        if self._fh is None:
            return
        line = json.dumps({
            "ts": int(time.time() * 1000),
            "tool": str(tool),
            "ms": round(max(0.0, (time.perf_counter() - started_perf) * 1000.0), 2),
            "ok": bool(ok),
            "agent": self.agent,
        }, ensure_ascii=False, separators=(",", ":"))
        try:
            self._fh.write(line + "\n")
            self._fh.flush()
        except OSError as exc:
            self._warn(f"cannot write trace file: {exc}")
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None

    def close(self) -> None:
        if self._fh is not None:
            try:
                self._fh.close()
            except Exception:
                pass
            self._fh = None


def _infer_agent(sock: str, explicit: Optional[str]) -> Optional[str]:
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip()
    match = re.search(r"agent(\d{1,2})", Path(str(sock)).name, re.IGNORECASE)
    if match:
        number = int(match.group(1))
        if 1 <= number <= 99:
            return f"Agent{number:02d}"
    return None


class Downstream:
    """Дочерний `horizon-ctl mcp`: построчный JSON-RPC, таймаут на запрос, без shell."""

    def __init__(self, ctl: str, sock: str, timeout: float = DEFAULT_TIMEOUT_S,
                 trace_file: Optional[str] = None, agent: Optional[str] = None, status_file=None,
                 danger_health=DEFAULT_DANGER_HEALTH, coord_file=None):
        self.ctl = str(ctl)
        self.sock = str(sock)
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._next_id = 1_000_000
        self._closed = False
        self.guard = safety.ActionGuard(agent, status_file, danger_health, coord_file)
        self._read_counts: dict[str, int] = {}
        self.block_until = 0.0
        # Bound the socket read as well: the game may spend time in find_path BEFORE start_task.
        argv = [self.ctl, "--socket", self.sock, "--timeout", "5", "mcp"]
        if Path(self.ctl).suffix.lower() == ".py":
            argv = [sys.executable, self.ctl, "--socket", self.sock, "mcp"]
        try:
            self.proc = subprocess.Popen(
                argv,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=None,  # stderr дочернего уходит в stderr прокси; stdout только JSON-RPC
                text=True,
                encoding="utf-8",
                errors="replace",
                bufsize=1,
            )
        except OSError as exc:
            raise DownstreamError(f"cannot start horizon-ctl MCP: {exc}") from exc
        self.tracer = TraceWriter(trace_file, agent)
        self._reader = threading.Thread(target=self._read_loop, daemon=True)
        self._reader.start()

    def _trace(self, tool: str, started_perf: float, ok: bool) -> None:
        try:
            self.tracer.write(tool, started_perf, ok)
        except Exception:
            pass  # трасса никогда не должна ломать MCP-поток

    def record_local_failure(self, tool: str) -> None:
        """Record a locally rejected action without forwarding it downstream."""
        self._trace(tool, time.perf_counter(), False)

    def _read_loop(self) -> None:
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._queue.put(line)
        except Exception:
            pass
        finally:
            self._queue.put(None)

    def _write(self, message: dict) -> None:
        if self.proc.stdin is None or self.proc.poll() is not None:
            raise DownstreamError("horizon-ctl MCP is not running")
        try:
            self.proc.stdin.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
            self.proc.stdin.flush()
        except (OSError, ValueError) as exc:
            raise DownstreamError(f"horizon-ctl MCP write failed: {exc}") from exc

    def _wait_for_id(self, want_id: int, timeout: float) -> dict:
        deadline = time.monotonic() + max(0.05, timeout)
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise DownstreamTimeout(f"horizon-ctl MCP did not answer within {timeout:.1f}s")
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise DownstreamTimeout(f"horizon-ctl MCP did not answer within {timeout:.1f}s")
            if line is None:
                self._queue.put(None)
                raise DownstreamError("horizon-ctl MCP closed stdout")
            line = line.strip()
            if not line:
                continue
            try:
                message = json.loads(line)
            except ValueError:
                continue  # не JSON-RPC (например, чужая строка в stdout) — игнорируем
            if isinstance(message, dict) and message.get("id") == want_id:
                return message
            # Уведомления и опоздавшие ответы на таймаутованные запросы отбрасываем.

    def request(self, message: dict, timeout: Optional[float] = None) -> dict:
        """Отправить запрос с внутренним id и вернуть ответ (id внутри — наш)."""
        limit = self.timeout if timeout is None else max(0.05, float(timeout))
        with self._lock:
            if self._closed:
                raise DownstreamError("horizon-ctl MCP is closed")
            self._next_id += 1
            rid = self._next_id
            out = dict(message)
            out["id"] = rid
            self._write(out)
            return self._wait_for_id(rid, limit)

    def notify(self, message: dict) -> None:
        with self._lock:
            if self._closed:
                return
            self._write(message)

    def _stop_motion(self) -> None:
        # A stop on the same stdio pipe would wait behind the stalled command.
        self.block_until = time.monotonic() + 3
        ctl = [sys.executable, self.ctl] if self.ctl.endswith('.py') else [self.ctl]
        started = time.perf_counter()
        try:
            proc = subprocess.run([*ctl, '--socket', self.sock, '--timeout', '1', 'stop'],
                                  stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                                  stderr=subprocess.DEVNULL, timeout=1.3, check=False)
            ok = proc.returncode == 0
        except (OSError, subprocess.TimeoutExpired):
            ok = False
        self._trace('stop', started, ok)

    def _checked_goto_travel(self, msg: dict, original: dict, read, deadline: float,
                             original_error: Exception) -> dict:
        """Manual far goto becomes bounded checked segments instead of step_limit refusal."""
        if (not isinstance(original, dict)
                or not all(safety.number(original.get(k)) for k in ('x', 'y', 'z'))):
            raise original_error
        near = original.get('near', .6)
        if not safety.number(near) or not .3 <= near <= 2.5:
            raise original_error
        tx, ty, tz = (float(original[k]) for k in ('x', 'y', 'z'))

        def position():
            parsed = _parse_state_data(read('state', {}))
            if parsed['screen'] != 'playing' or parsed['dead'] or parsed['position'] is None:
                raise safety.Refusal('not_ready', 'Нет позиции для длинного перехода; нужен свежий снимок.')
            return parsed['position'], (parsed['health'] is not None and parsed['health'] <= self.guard.danger_health) or (
                _valid_number(parsed['food']) and parsed['food'] <= 6)

        pos, critical = position()
        if not -2.05 <= ty - pos[1] <= 2.05:
            # Target y is often a resource block, not a standable cell: snap to nearby ground.
            cy = math.floor(pos[1])
            for level in list(range(cy, cy - 18, -1)) + list(range(cy + 1, cy + 9)):
                if time.monotonic() + .35 >= deadline:
                    raise original_error
                try:
                    feet = read('block', {'x': math.floor(tx), 'y': level, 'z': math.floor(tz)})
                    head = read('block', {'x': math.floor(tx), 'y': level + 1, 'z': math.floor(tz)})
                    below = read('block', {'x': math.floor(tx), 'y': level - 1, 'z': math.floor(tz)})
                except safety.Refusal:
                    continue
                if any(not isinstance(d, dict) or d.get('loaded') is not True for d in (feet, head, below)):
                    continue
                if (safety.item(feet.get('block')) in safety.AIR
                        and safety.item(head.get('block')) in safety.AIR
                        and safety.safe_floor(safety.item(below.get('block')))):
                    norm_args = {'x': tx, 'y': level, 'z': tz}
                    if 'near' in original:
                        norm_args['near'] = original['near']
                    norm_args['timeout'] = min(3.0, max(.2, deadline - time.monotonic() - .1))
                    norm_msg = dict(msg, params=dict(msg['params'], arguments=norm_args))
                    left = deadline - time.monotonic()
                    if left < .25:
                        raise original_error
                    return self._checked_request(norm_msg, 'goto', max(.2, min(3.0, left - .1)))
            raise original_error
        floor_x, floor_z = math.floor(pos[0]), math.floor(pos[2])
        limit = 3 if critical else (4 if pos[1] < safety.LOW_Y else float(safety.STEP))
        if math.hypot(math.floor(tx) - floor_x, math.floor(tz) - floor_z) <= limit:
            # step_limit was caused by low-Y/critical step limit, not distance.
            raise original_error
        segments = 0
        while segments < 24:
            left = deadline - time.monotonic()
            if left < .4:
                raise safety.Refusal('time_budget', 'Длинный переход не завершён за один вызов; продолжай со свежим снимком.')
            pos, critical = position()
            limit = 3 if critical else (4 if pos[1] < safety.LOW_Y else float(safety.STEP))
            floor_x, floor_z, floor_y = math.floor(pos[0]), math.floor(pos[2]), math.floor(pos[1])
            grid_distance = math.hypot(math.floor(tx) - floor_x, math.floor(tz) - floor_z)
            if grid_distance <= limit and -2 <= ty - floor_y <= 2:
                final_args = {k: original[k] for k in ('x', 'y', 'z') if k in original}
                if 'near' in original:
                    final_args['near'] = original['near']
                final_args['timeout'] = min(3.0, max(.2, left - .1))
                final_msg = dict(msg, params=dict(msg['params'], arguments=final_args))
                return self._checked_request(final_msg, 'goto', max(.2, min(3.0, left - .1)))
            dx, dz = tx - pos[0], tz - pos[2]
            horizontal = math.hypot(dx, dz)
            if horizontal < .1:
                raise original_error
            step_len = min(max(1.0, limit - 2.0), horizontal)
            wx = wz = None
            while step_len >= .7:
                wx = math.floor(pos[0] + dx / horizontal * step_len)
                wz = math.floor(pos[2] + dz / horizontal * step_len)
                if (wx, wz) != (floor_x, floor_z) and math.hypot(wx - floor_x, wz - floor_z) <= limit - .05:
                    break
                step_len *= .7
            if wx is None or step_len < .7:
                raise original_error
            seg_args = {'x': wx, 'y': floor_y, 'z': wz, 'near': 1.2,
                        'timeout': min(3.0, max(.2, left - .1))}
            seg_msg = dict(msg, params=dict(msg['params'], arguments=seg_args))
            reply = self._checked_request(seg_msg, 'goto', max(.2, min(3.0, left - .1)))
            failed, _detail, _kind = _reply_error_details(reply)
            if failed:
                return reply
            data = None
            try:
                data = json.loads(reply['result']['content'][0]['text'])
            except (KeyError, TypeError, ValueError, IndexError):
                pass
            if isinstance(data, dict) and (data.get('error') or data.get('ok') is False):
                return reply
            after, _ = position()
            if math.hypot(after[0] - pos[0], after[2] - pos[2]) < .25:
                raise safety.Refusal('stalled', 'Переход не сдвинул игрока; проверь препятствие или цель.')
            segments += 1
        raise original_error

    def _checked_goto_approach(self, msg: dict, original: dict, read, deadline: float,
                               original_error: Exception) -> dict:
        """Manual goto onto a trunk/ore/non-foot cell: try the nearest standable neighbour."""
        if (not isinstance(original, dict)
                or not all(safety.number(original.get(k)) for k in ('x', 'y', 'z'))):
            raise original_error
        tx, ty, tz = (float(original[k]) for k in ('x', 'y', 'z'))
        near = original.get('near', .6)
        if not safety.number(near) or not .3 <= near <= 2.5:
            raise original_error
        bx, bz = math.floor(tx), math.floor(tz)
        offsets = [(1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1), (0, 0)]
        for dy in (0, -1, 1):
            cy = math.floor(ty) + dy
            for dx, dz in offsets:
                if dx == 0 and dz == 0 and dy == 0:
                    continue
                if time.monotonic() + .35 >= deadline:
                    raise original_error
                cx, cz = bx + dx, bz + dz
                try:
                    feet = read('block', {'x': cx, 'y': cy, 'z': cz})
                    head = read('block', {'x': cx, 'y': cy + 1, 'z': cz})
                    below = read('block', {'x': cx, 'y': cy - 1, 'z': cz})
                except safety.Refusal:
                    continue
                if any(not isinstance(d, dict) or d.get('loaded') is not True for d in (feet, head, below)):
                    continue
                if (safety.item(feet.get('block')) not in safety.AIR
                        or safety.item(head.get('block')) not in safety.AIR
                        or not safety.safe_floor(safety.item(below.get('block')))):
                    continue
                left = deadline - time.monotonic()
                if left < .25:
                    raise original_error
                approach_args = {'x': cx, 'y': cy, 'z': cz, 'near': .6,
                                 'timeout': min(3.0, max(.2, left - .1))}
                approach_msg = dict(msg, params=dict(msg['params'], arguments=approach_args))
                reply = self._checked_request(approach_msg, 'goto', max(.2, min(3.0, left - .1)))
                failed, _detail, kind = _reply_error_details(reply)
                if not failed:
                    return reply
                if kind not in ('bad_step', 'obstacle', 'unsafe_ground', 'step_limit', 'deep_step'):
                    return reply
        raise original_error

    def _checked_request(self, msg: dict, name: str, timeout: float) -> dict:
        params = msg['params']
        args = params.get('arguments') or {}
        deadline = time.monotonic() + min(timeout, self.timeout, TOOL_TIMEOUT_CAPS.get(name, self.timeout))

        def read(tool, fields):
            left = deadline - time.monotonic()
            if left <= .05:
                raise safety.Refusal('probe_timeout', 'Бюджет проверки исчерпан; сократи шаг.')
            # Probe only raw observations; no recursive policy state or action requests.
            if tool not in ('state', 'block', 'inventory', 'find_block', 'entities'):
                raise safety.Refusal('probe_failed', 'Нужен снимок.')
            answer = self.call_tool(tool, fields, timeout=min(1.2, left), observation=True)
            if not answer.ok or not isinstance(answer.data, dict):
                raise safety.Refusal('probe_failed', 'Нет свежих данных для действия; жди новый снимок.')
            return answer.data

        moving = name in (*ACTION_SECONDS, 'collect')
        try:
            if not isinstance(args, dict):
                raise safety.Refusal('bad_args', 'Нужен объект аргументов.')
            if moving and time.monotonic() < self.block_until:
                raise safety.Refusal('motion_cooldown', 'После timeout дождись свежего состояния.')
            try:
                args = self.guard.check(name, args, read)
            except safety.Refusal as exc:
                if name == 'goto' and isinstance(args, dict) and exc.code == 'step_limit':
                    try:
                        return self._checked_goto_travel(msg, args, read, deadline, exc)
                    except safety.Refusal as travel_exc:
                        if travel_exc is exc or travel_exc.code == 'step_limit':
                            return self._checked_goto_approach(msg, args, read, deadline, exc)
                        raise
                if name == 'goto' and isinstance(args, dict) and exc.code in ('bad_step', 'obstacle'):
                    return self._checked_goto_approach(msg, args, read, deadline, exc)
                raise
            left = deadline - time.monotonic()
            if left < .05:
                raise safety.Refusal('probe_timeout', 'Сократи шаг.')
            if name in ACTION_SECONDS:
                requested = args.get('timeout', ACTION_SECONDS[name])
                if not safety.number(requested) or requested <= 0:
                    raise safety.Refusal('bad_timeout', 'timeout в секундах > 0.')
                seconds = min(requested, ACTION_SECONDS[name], max(.05, left - .3))
                args = dict(args, timeout=round(seconds, 2))
                left = min(left, seconds + 1.0)
            if name == 'use_item' and safety.number(args.get('hold')):
                args = dict(args, hold=min(args['hold'], 2.0))
            outbound = dict(msg, params=dict(params, arguments=args))
            try:
                reply = self.request(outbound, timeout=left)
            except DownstreamTimeout:
                if moving:
                    self._stop_motion()
                raise
            if moving:
                failed, detail, kind = _reply_error_details(reply)
                if failed and (kind == 'timeout' or 'timed out' in detail.lower() or 'timeout' in detail.lower()):
                    self._stop_motion()
            if name == 'respawn':
                self.guard.site.clear()
                self.guard.publish_team_site(end=True)
            if name in ('break', 'place', 'collect') and isinstance(reply.get('result'), dict):
                result = reply['result']
                try:
                    data = json.loads(result['content'][0]['text'])
                except (KeyError, TypeError, ValueError, IndexError):
                    return reply
                if isinstance(data, dict):
                    work, target = self.guard.pending or (None, None)
                    changed = not result.get('isError') and not data.get('error') and data.get('ok') is not False
                    end = self.guard.site.outcome(work, target, changed, data)
                    if work == 'dig':
                        self.guard.publish_team_site(end=bool(end))
                    if work or end:
                        data.update(worksite=self.guard.site.snapshot(), checkpoint=end)
                        result['content'][0]['text'] = json.dumps(data, ensure_ascii=False)
                        if 'structuredContent' in result:
                            result['structuredContent'] = data
            return reply
        except safety.Refusal as exc:
            data = {'ok': False, 'error': str(exc), 'kind': exc.code}
            if self.guard.site.snapshot():
                data['worksite'] = self.guard.site.snapshot()
            result = {'isError': True, 'content': [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}]}
            return {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': _modern_frame(result, params, None)}

    def call_tool(self, name: str, arguments: dict, timeout: float, *, observation=False) -> ToolResult:
        msg = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        started = time.perf_counter()
        try:
            if observation:
                reply = self.request(msg, timeout=timeout)
            else:
                reply = self._checked_request(msg, name, timeout)
        except DownstreamTimeout as exc:
            self._trace(name, started, False)
            return ToolResult(False, error=str(exc), kind="timeout")
        except DownstreamError as exc:
            self._trace(name, started, False)
            return ToolResult(False, error=str(exc), kind="connection")
        if "error" in reply:
            self._trace(name, started, False)
            err = reply.get("error")
            if isinstance(err, dict):
                text = str(err.get("message") or "rpc error")
            else:
                text = str(err)
            return ToolResult(False, raw=json.dumps(reply), error=text, kind="rpc")
        result = reply.get("result")
        if not isinstance(result, dict):
            self._trace(name, started, False)
            return ToolResult(False, error="horizon-ctl returned no tool result")
        self._trace(name, started, not bool(result.get("isError")))
        texts = []
        content = result.get("content")
        if isinstance(content, list):
            for block in content:
                if isinstance(block, dict) and block.get("type") == "text" and isinstance(block.get("text"), str):
                    texts.append(block["text"])
        raw = texts[0] if texts else ""
        data: Any = None
        try:
            data = json.loads(raw)
        except (ValueError, TypeError):
            pass
        if bool(result.get("isError")):
            if isinstance(data, dict) and data.get("error"):
                err_text = str(data["error"])
                kind = str(data.get("kind") or "")
            else:
                err_text = raw or "tool failed"
                kind = ""
            return ToolResult(False, data=data, raw=raw, error=err_text, kind=kind)
        return ToolResult(True, data=data, raw=raw)

    def _read_limit(self, name: str):
        if name in READ_LIMITS:
            count = self._read_counts.get(name, 0) + 1
            self._read_counts[name] = count
            if count > READ_LIMITS[name]:
                return {'ok': False, 'kind': 'too_many_observations',
                        'error': ('Хватит повторных наблюдений: снимок уже есть. Выполни действие '
                                  '(goto/break/place/select/macro) или смени цель, не вызывай '
                                  f'{name} серией.')}
        else:
            self._read_counts.clear()
        return None

    def forward_tool_call(self, msg: dict, name: str, timeout: float) -> dict:
        """Переслать разрешённый tools/call и записать тайминг в трассу."""
        started = time.perf_counter()
        blocked = self._read_limit(name)
        if blocked is not None:
            self._trace(name, started, False)
            result = {'isError': True,
                      'content': [{'type': 'text', 'text': json.dumps(blocked, ensure_ascii=False)}]}
            return {'jsonrpc': '2.0', 'id': msg.get('id'), 'result': result}
        try:
            reply = self._checked_request(msg, name, timeout)
        except Exception:
            self._trace(name, started, False)
            raise
        reply["id"] = msg.get("id")
        result = reply.get("result")
        ok = "error" not in reply and isinstance(result, dict) and not bool(result.get("isError"))
        if ok and name == 'find_block':
            block = safety.item((msg['params'].get('arguments') or {}).get('block'))
            if block.endswith(('_log', '_wood')):
                # Never leak the rejected coordinates in either MCP representation.
                state = self.call_tool('state', {}, min(1.2, timeout))
                origin = _parse_state_data(state.data if state.ok else None)['position']
                try:
                    raw = json.loads(result['content'][0]['text'])
                    nearest = [r for r in raw['nearest'] if isinstance(r, dict) and safety.surface_log(r.get('pos'), origin)]
                    data = {'block': block, 'count': len(nearest), 'nearest': nearest,
                            'filtered': len(raw['nearest']) - len(nearest),
                            'hint': 'Только кандидаты у поверхности, не видимость. Нет доступных — смени сектор.'}
                    if origin is None:
                        raise ValueError('no position')
                except (KeyError, IndexError, TypeError, ValueError):
                    data = {'error': 'Нет достоверного снимка поверхности.', 'kind': 'probe_failed'}
                    result['isError'] = True
                    ok = False
                result['content'] = [{'type': 'text', 'text': json.dumps(data, ensure_ascii=False)}]
                if 'structuredContent' in result:
                    result['structuredContent'] = data
        self._trace(name, started, ok)
        return reply

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        try:
            self.tracer.close()
        except Exception:
            pass
        proc = self.proc
        try:
            if proc.stdin is not None:
                proc.stdin.close()
        except Exception:
            pass
        try:
            proc.wait(timeout=3.0)
        except subprocess.TimeoutExpired:
            try:
                proc.terminate()
                proc.wait(timeout=2.0)
            except Exception:
                try:
                    proc.kill()
                except Exception:
                    pass
            try:
                proc.wait(timeout=2.0)
            except Exception:
                pass


def _now_remaining(deadline: float) -> float:
    return deadline - time.monotonic()


DUPLICATE_STATION_RADIUS = 6
STATION_ITEMS = frozenset({
    "crafting_table", "furnace", "chest", "barrel", "blast_furnace",
    "smoker", "anvil", "enchanting_table",
})


def _duplicate_station_blocked(downstream: Downstream, arguments: dict, timeout: float) -> Optional[dict]:
    """Не даём агенту ставить 2-й верстак/печь/сундук рядом с уже стоящим (headless-дубли)."""
    if not isinstance(arguments, dict):
        return None
    raw_item = arguments.get("item")
    if not isinstance(raw_item, str) or not raw_item.strip():
        return None
    item = raw_item.strip().lower().split(":")[-1]
    if item not in STATION_ITEMS:
        return None
    try:
        fb = downstream.call_tool(
            "find_block",
            {"block": item, "radius": DUPLICATE_STATION_RADIUS},
            timeout=max(0.5, min(2.5, timeout)),
        )
    except Exception:
        return None
    if not fb.ok or not isinstance(fb.data, dict):
        return None
    nearest = fb.data.get("nearest")
    if isinstance(nearest, list) and nearest:
        return {
            "error": f"{item} already exists within {DUPLICATE_STATION_RADIUS} blocks",
            "kind": "duplicate_station",
            "item": item,
            "nearest": nearest[:1],
            "hint": "use the existing station; do not place another; one shared station per base",
        }
    return None


def _door_interact_arguments(downstream: Downstream, arguments: dict, timeout: float) -> dict:
    """Если interact нацелен на верхнюю половину двери — переводит на нижнюю (headless door fix)."""
    if not isinstance(arguments, dict):
        return arguments
    coords = [arguments.get(k) for k in ("x", "y", "z")]
    if not all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in coords):
        return arguments
    x, y, z = (int(v) for v in coords)
    try:
        probe = downstream.call_tool("block", {"x": x, "y": y, "z": z},
                                     timeout=max(0.5, min(2.5, timeout)))
    except Exception:
        return arguments
    if not probe.ok or not isinstance(probe.data, dict):
        return arguments
    block = probe.data.get("block") or probe.data.get("id") or ""
    if not isinstance(block, str) or not block.strip().lower().endswith("_door"):
        return arguments
    props = probe.data.get("properties") or probe.data.get("state") or {}
    half = ""
    if isinstance(props, dict):
        half = str(props.get("half") or "")
    elif isinstance(props, str):
        half = props
    if "half=upper" in half or half == "upper":
        adjusted = dict(arguments)
        adjusted["y"] = y - 1
        return adjusted
    return arguments


def _pos3(value: Any) -> Optional[tuple[int, int, int]]:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
            return int(value[0]), int(value[1]), int(value[2])
    return None


def _valid_number(value: Any) -> bool:
    return safety.number(value)


def _vec3(value: Any) -> Optional[tuple[float, float, float]]:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        if all(_valid_number(v) for v in value):
            return float(value[0]), float(value[1]), float(value[2])
    return None


def _parse_state_data(data: Any) -> dict:
    """Мягкий разбор ответа state (форма Horizon: screen, player.health/position)."""
    out: dict[str, Any] = {"dead": False, "health": None, "position": None, "food": None,
                           "screen": None, "player_present": False, "yaw": None, "held": None}
    if not isinstance(data, dict):
        return out
    screen = data.get("screen")
    out["screen"] = screen if isinstance(screen, str) else None
    player = data.get("player")
    health = None
    position = None
    dead = out["screen"] in ("dead", "death") or data.get("dead") is True
    if isinstance(player, dict):
        out["player_present"] = True
        if _valid_number(player.get("health")):
            health = float(player["health"])
        if _valid_number(player.get("food")):
            out["food"] = player["food"]
        if player.get("dead") is True or player.get("is_dead") is True:
            dead = True
        position = _vec3(player.get("position")) or _vec3(player.get("block_pos"))
        if _valid_number(player.get("yaw")):
            out["yaw"] = float(player["yaw"])
    held = data.get("held")
    if isinstance(held, dict) and isinstance(held.get("item"), str):
        out["held"] = held["item"]
    # Терпимость к упрощённым/будущим формам: health/position на верхнем уровне.
    if health is None and _valid_number(data.get("health")):
        health = float(data["health"])
    if position is None:
        position = _vec3(data.get("position")) or _vec3(data.get("block_pos"))
    if health is not None and health <= 0:
        dead = True
    out["health"] = health
    out["position"] = position
    out["dead"] = dead
    return out


def _extract_entities(data: Any) -> Optional[list]:
    """Список сущностей из ответа entities или None, если форма не распознана."""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        entities = data.get("entities")
        if isinstance(entities, list):
            return entities
        for key in ("result", "data"):
            nested = data.get(key)
            if isinstance(nested, dict) and isinstance(nested.get("entities"), list):
                return nested["entities"]
            if isinstance(nested, list):
                return nested
    return None


def _is_hostile_entity(entity: Any) -> bool:
    if not isinstance(entity, dict):
        return False
    if (entity.get('kind') == 'player' or safety.item(entity.get('type')) == 'player'
            or (_valid_number(entity.get('health')) and entity['health'] <= 0)):
        return False
    explicit = entity.get("hostile")
    if isinstance(explicit, bool):
        return explicit
    kind = entity.get("kind")
    if isinstance(kind, str) and kind in ("item", "orb"):
        return False
    typ = entity.get("type")
    if not isinstance(typ, str) or not typ:
        typ = entity.get("id_type") if isinstance(entity.get("id_type"), str) else ""
    if not typ:
        return False
    base = typ.strip().lower().split(":")[-1]
    return base in HOSTILE_TYPES and base not in ('enderman','zombified_piglin')


def _item_id(value: Any, field: str) -> str:
    if not isinstance(value, str) or not ITEM_RE.match(value.strip().lower()):
        raise MacroValidation(f"{field} must be an item id like wooden_pickaxe or minecraft:oak_log")
    text = value.strip().lower()
    return text[len("minecraft:"):] if text.startswith("minecraft:") else text


def _int_arg(arguments: dict, key: str, default: int, lo: int, hi: int) -> int:
    value = arguments.get(key, default)
    if value is None:
        return default
    if type(value) is not int:
        raise MacroValidation(f"{key} must be an integer")
    return max(lo, min(hi, value))


def _bool_arg(arguments: dict, key: str, default: bool) -> bool:
    value = arguments.get(key, default)
    if value is None:
        return default
    if type(value) is not bool:
        raise MacroValidation(f"{key} must be a boolean")
    return value


def _count_of(counts: Any, item: str) -> int:
    if not isinstance(counts, dict):
        return 0
    for key in (item, f"minecraft:{item}"):
        value = counts.get(key)
        if type(value) is int:
            return value
    return 0


def _positive_delta(before: Any, after: Any) -> dict[str, int]:
    out: dict[str, int] = {}
    if not isinstance(before, dict) or not isinstance(after, dict):
        return out
    keys = set(before) | set(after)
    for key in sorted(keys):
        b = before.get(key, 0)
        a = after.get(key, 0)
        if type(b) is not int:
            b = 0
        if type(a) is not int:
            a = 0
        if a > b:
            out[str(key)] = a - b
    return out


class MacroRunner:
    """Макросы поверх уже разрешённых инструментов MCP; никаких прямых действий в обход."""

    def __init__(self, downstream: Downstream, budget: float = DEFAULT_MACRO_BUDGET_S,
                 craft_wait: float = DEFAULT_CRAFT_WAIT_S,
                 macro_radius: float = DEFAULT_MACRO_RADIUS,
                 danger_health: float = DEFAULT_DANGER_HEALTH,
                 danger_radius: float = DEFAULT_DANGER_RADIUS):
        self.downstream = downstream
        self.budget = max(0.3, float(budget))
        self.craft_wait = max(0.1, float(craft_wait))
        self.radius = max(1.0, min(64.0, float(macro_radius)))
        self.danger_health = max(0.0, float(danger_health))
        self.danger_radius = max(0.0, min(64.0, float(danger_radius)))
        self.deadline = time.monotonic() + self.budget
        self.tool_calls = 0
        self._known_pos: Optional[tuple[float, float, float]] = None
        self._bad_trunks = {}

    # --- инфраструктура ---
    def _call(self, tool: str, arguments: dict, cap: float) -> ToolResult:
        remaining = _now_remaining(self.deadline)
        if remaining <= 0.25:
            raise MacroBudgetExceeded(f"macro time budget {self.budget:g}s exhausted before {tool}")
        self.tool_calls += 1
        timeout = min(float(cap), remaining, TOOL_TIMEOUT_CAPS.get(tool, float(cap)))
        return self.downstream.call_tool(tool, arguments, timeout=timeout)

    def run(self, name: str, arguments: dict) -> dict:
        started = time.monotonic()
        self.tool_calls = 0
        # Every macro stays shorter than the 25s turn so a timeout does not cut it mid-flight.
        self.deadline = started + min(self.budget, 16.0 if name == 'macro_travel' else 15.0)
        self._bad_trunks = {k: t for k, t in self._bad_trunks.items() if t > started}
        self._known_pos = None
        try:
            if not isinstance(arguments, dict):
                raise MacroValidation("arguments must be an object")
            # Одна проверка опасности до старта макроса (state + entities, только allowlist).
            self._check_danger()
            if name == "macro_chop_tree":
                summary = self._chop_tree(arguments)
            elif name == "macro_craft":
                summary = self._craft_tool(arguments)
            elif name == "macro_make_basic_tools":
                summary = self._make_basic_tools(arguments)
            elif name == "macro_travel":
                summary = self._travel(arguments)
            elif name == "macro_dig_stairs":
                summary = self._dig_stairs(arguments)
            else:
                raise MacroValidation(f"unknown macro {name}")
        except MacroValidation as exc:
            summary = {"ok": False, "error": str(exc), "stopped_reason": "invalid_arguments"}
        except DangerAbort as exc:
            summary = {"ok": False, "error": f"danger: {exc}", "aborted": "danger",
                       "danger": exc.details}
        except MacroBudgetExceeded as exc:
            summary = {"ok": False, "error": str(exc), "stopped_reason": "time_budget"}
        summary["macro"] = name
        summary["tool_calls"] = self.tool_calls
        summary.setdefault("duration_s", round(time.monotonic() - started, 2))
        summary["ok"] = bool(summary.get("ok"))
        if not summary["ok"] and not summary.get("error"):
            summary["error"] = str(summary.get("stopped_reason") or "macro failed")
        return summary

    # --- общие части ---
    def _check_danger(self) -> None:
        """Дешёвая проверка state/entities перед стартом и между шагами; бросает DangerAbort."""
        st = self._call("state", {}, cap=8)
        parsed = _parse_state_data(st.data if st.ok else None)
        if parsed["position"] is not None:
            self._known_pos = parsed["position"]
        health = parsed["health"]
        screen = parsed["screen"]
        if parsed["dead"] or (health is not None and health <= 0):
            details = {"reason": "dead", "health": health, "screen": screen}
            raise DangerAbort(f"dead (screen={screen}, health={health})", details)
        if not st.ok or screen != 'playing' or health is None or parsed['position'] is None or st.data.get('busy'):
            raise DangerAbort('state unavailable or busy', {'reason': 'not_ready'})
        player = st.data.get('player') or {}
        if player.get('hurt_time', 0) or (_valid_number(player.get('food')) and player['food'] <= 6):
            raise DangerAbort('hurt or hungry', {'reason': 'hurt_or_hungry'})
        if health <= self.danger_health:
            details = {"reason": "low_health", "health": health, "threshold": self.danger_health}
            raise DangerAbort(f"health {health:g} <= {self.danger_health:g} (threshold)", details)
        if self.danger_radius <= 0:
            return
        ent = self._call("entities", {"radius": self.danger_radius}, cap=8)
        entities = _extract_entities(ent.data) if ent.ok else None
        if entities is None:
            raise DangerAbort('cannot verify entities', {'reason': 'not_ready'})
        hostiles: list[dict[str, Any]] = []
        for entity in entities:
            if not _is_hostile_entity(entity):
                continue
            dist_val: Optional[float] = None
            raw_dist = entity.get("distance") if isinstance(entity, dict) else None
            if _valid_number(raw_dist):
                dist_val = float(raw_dist)
            elif isinstance(entity, dict) and self._known_pos is not None:
                epos = _vec3(entity.get("pos"))
                if epos is not None:
                    dist_val = math.dist(self._known_pos, epos)
            if dist_val is not None and dist_val > self.danger_radius:
                continue
            typ = entity.get("type") if isinstance(entity, dict) and isinstance(entity.get("type"), str) else "hostile"
            info: dict[str, Any] = {"type": typ}
            if dist_val is not None:
                info["distance"] = round(dist_val, 2)
            if isinstance(entity, dict) and _valid_number(entity.get("id")):
                info["id"] = int(entity["id"])
            hostiles.append(info)
        if hostiles:
            hostiles.sort(key=lambda h: h.get("distance", 1e9))
            details = {"reason": "hostile", "radius": self.danger_radius,
                       "count": len(hostiles), "hostiles": hostiles[:5]}
            first = hostiles[0]
            dist_text = f" at {first['distance']:g}" if "distance" in first else ""
            raise DangerAbort(
                f"{len(hostiles)} hostile within {self.danger_radius:g} blocks "
                f"({first['type']}{dist_text})", details)

    def _player_y(self) -> tuple[Optional[float], str]:
        st = self._call("state", {}, cap=10)
        if not st.ok:
            return None, f"state failed: {st.error}"
        parsed = _parse_state_data(st.data)
        if parsed["dead"]:
            return None, f"player is dead (screen={parsed['screen']})"
        pos = parsed["position"]
        if pos is None:
            if not parsed["player_present"]:
                return None, f"no player in state (screen={parsed['screen']})"
            return None, "state has no player position"
        self._known_pos = pos
        return math.floor(pos[1]), ""

    def _crafting_table_nearby(self) -> tuple[Optional[bool], str]:
        """Check the actual world, not the inventory, for a usable workbench."""
        fb = self._call("find_block", {"block": "crafting_table", "radius": DUPLICATE_STATION_RADIUS}, cap=2)
        if not fb.ok:
            return None, fb.error or "find_block failed"
        try:
            found = safety.nearest_station(fb.data, self._known_pos)
        except safety.Refusal as exc:
            return None, str(exc)
        if found and found[0] > 4:
            return False, f'approach common crafting_table at {found[1]} within 4 blocks'
        return bool(found), ''

    # --- macro_chop_tree ---
    def _resolve_log_type(self, log_type: Optional[str], radius: int, errors: list[str], exclude=()) -> Optional[str]:
        if log_type:
            return log_type
        best: Optional[tuple[float, str]] = None
        for candidate in LOG_CANDIDATES:
            if candidate in exclude:
                continue
            fb = self._call("find_block", {"block": candidate, "radius": radius}, cap=20)
            if not fb.ok:
                errors.append(f"find_block {candidate}: {fb.error}")
                if fb.kind in ('timeout', 'connection', 'busy'):
                    break
                continue
            data = fb.data if isinstance(fb.data, dict) else {}
            nearest = data.get("nearest")
            if not isinstance(nearest, list) or not nearest:
                continue
            for row in nearest:
                pos = row.get('pos') if isinstance(row, dict) else None
                if not safety.surface_log(pos, self._known_pos) or (pos[0], pos[2]) in self._bad_trunks:
                    continue
                dist = math.dist(self._known_pos, [v + .5 for v in pos])
                if dist <= radius and (best is None or dist < best[0]):
                    best = (dist, candidate)
        return best[1] if best else None

    def _chop_tree(self, arguments: dict) -> dict:
        count = _int_arg(arguments, "count", 4, 1, MAX_CHOP_COUNT)
        radius_arg = _int_arg(arguments, "radius", 32, 1, 64)
        # Радиус find_block/кандидатов/collect ограничен и аргументом, и --macro-radius.
        effective_radius = min(float(radius_arg), self.radius)
        find_radius = max(1, min(64, int(math.floor(effective_radius))))
        raw_log_type = arguments.get("log_type")
        log_type = None
        if raw_log_type is not None:
            log_type = _item_id(raw_log_type, "log_type")
            if log_type not in LOG_CANDIDATES:
                raise MacroValidation('log_type must be an overworld tree log')

        summary: dict[str, Any] = {
            "ok": False, "log_type": log_type, "requested": count,
            "logs_collected": 0, "items": {}, "attempts": 0,
            "rejected_out_of_radius": 0, "macro_radius": self.radius,
            "errors": [], "warnings": [], "stopped_reason": None,
        }
        errors: list[str] = summary["errors"]
        warnings: list[str] = summary["warnings"]

        def apply_danger(exc: DangerAbort) -> dict:
            summary["ok"] = False
            summary["aborted"] = "danger"
            summary["error"] = f"danger: {exc}"
            summary["danger"] = exc.details
            summary["errors"] = errors[-6:]
            summary["warnings"] = warnings[-4:]
            return summary

        try:
            player_y, state_err = self._player_y()
            if player_y is None:
                summary["error"] = state_err
                summary["stopped_reason"] = "state_failed"
                return summary
            if player_y < safety.LOW_Y:
                summary.update(stopped_reason='exit_ravine', error='Не руби внизу: короткие шаги на уступы вверх, к свету.')
                return summary
            inv_before = self._call("inventory", {}, cap=12)
            if not inv_before.ok:
                summary["error"] = f"inventory failed: {inv_before.error}"
                summary["stopped_reason"] = "inventory_failed"
                return summary
            counts_before = inv_before.data.get("counts") if isinstance(inv_before.data, dict) else {}
            if not log_type:
                log_type = self._resolve_log_type(None, find_radius, errors)
                summary["log_type"] = log_type
                if not log_type:
                    summary["stopped_reason"] = "no_logs_found"
                    summary["error"] = "Нет подходящих стволов у поверхности: смени сектор, пройди 4–6 блоков по ровному."
                    return summary

            attempted: set[tuple[int, int, int]] = set()
            failures = 0
            max_attempts = count + 2
            excluded = set()
            logs = 0
            stop_reason = "count_reached"
            try:
                while logs < count:
                    if failures >= 2:
                        stop_reason = 'change_sector'
                        break
                    if _now_remaining(self.deadline) <= 0.5:
                        stop_reason = "time_budget"
                        break
                    fb = self._call("find_block", {"block": log_type, "radius": find_radius}, cap=20)
                    if not fb.ok:
                        errors.append(f"find_block {log_type}: {fb.error}")
                        stop_reason = "find_block_failed"
                        break
                    data = fb.data if isinstance(fb.data, dict) else {}
                    nearest = data.get("nearest")
                    candidates: list[tuple[int, int, int]] = []
                    rejected_now = False
                    if isinstance(nearest, list):
                        for entry in nearest:
                            if not isinstance(entry, dict):
                                continue
                            pos = _pos3(entry.get("pos"))
                            if (not safety.surface_log(pos, self._known_pos) or pos in attempted
                                    or (pos[0], pos[2]) in self._bad_trunks):
                                continue
                            if self._known_pos is not None:
                                center = (pos[0] + 0.5, pos[1] + 0.5, pos[2] + 0.5)
                                if math.dist(self._known_pos, center) > effective_radius:
                                    summary["rejected_out_of_radius"] += 1
                                    rejected_now = True
                                    continue
                            candidates.append(pos)
                    if not candidates:
                        if raw_log_type is None and failures and not excluded:
                            excluded.add(log_type)
                            fresh = self._resolve_log_type(None, find_radius, errors, excluded)
                            if fresh:
                                log_type = summary['log_type'] = fresh
                                continue
                        stop_reason = ("no_logs_within_radius"
                                       if (rejected_now or summary["rejected_out_of_radius"] > 0)
                                       else "no_more_logs")
                        break
                    pos = candidates[0]
                    attempted.add(pos)
                    if len(attempted) > max_attempts:
                        stop_reason = "too_many_failed_attempts"
                        break
                    summary["attempts"] = len(attempted)
                    x, y, z = pos

                    # Danger между шагами: перед перемещением.
                    self._check_danger()

                    px, py, pz = self._known_pos
                    if not safety.surface_log(pos, self._known_pos):
                        stop_reason = 'exit_ravine'
                        break
                    if math.hypot(x - math.floor(px), z - math.floor(pz)) > safety.STEP:
                        summary['surface_target'] = list(pos)
                        approach = self._travel({'x': x, 'y': math.floor(py), 'z': z,
                                                 'near': 2.2, 'max_steps': 4})
                        summary['approach'] = {k: approach.get(k) for k in
                                               ('arrived', 'steps', 'distance_before', 'distance_remaining', 'stopped_reason')}
                        if approach.get('aborted') == 'danger':
                            raise DangerAbort(str(approach.get('error')), approach.get('danger'))
                        if not approach.get('arrived'):
                            stop_reason = approach.get('stopped_reason') or 'approach_failed'
                            errors.append(f"approach: {stop_reason}")
                            if stop_reason in ('danger', 'time_budget', 'timeout', 'connection', 'busy', 'max_steps'):
                                break
                            self._bad_trunks[x, z] = time.monotonic() + 35
                            failures += 1
                            continue
                        self._check_danger()
                        px, py, pz = self._known_pos
                    # A high trunk is not a destination for the player's feet. Check the route
                    # through the same guard as manual goto, and skip A* for in-reach logs.
                    if math.dist((px, py + 1.6, pz), (x + .5, y + .5, z + .5)) > 3.6:
                        g = self._call('goto', dict(x=x, y=math.floor(py), z=z, near=2.2, timeout=3), cap=6)
                        if not g.ok:
                            self._bad_trunks[x, z] = time.monotonic() + 35
                            failures += 1
                            errors.append(f'goto: {g.kind or "failed"}')
                            if g.kind in ('timeout', 'connection', 'busy', 'motion_cooldown', 'probe_failed'):
                                stop_reason = g.kind
                                break
                            continue
                        self._check_danger()
                    current = self._call('block', dict(x=x, y=y, z=z), cap=1.2)
                    if (not current.ok or not isinstance(current.data, dict)
                            or safety.item(current.data.get('block')) != log_type):
                        failures += 1
                        continue

                    la = self._call("look_at", {
                        "x": x + 0.5, "y": y + 0.5, "z": z + 0.5,
                    }, cap=10)
                    if not la.ok:
                        failures += 1
                        errors.append(f"look_at {list(pos)}: {la.error}")
                        self._bad_trunks[x, z] = time.monotonic() + 35
                        continue

                    remaining = _now_remaining(self.deadline)
                    break_timeout = max(1.0, min(12.0, remaining - 0.8))
                    br = self._call("break", {
                        "x": x, "y": y, "z": z, "timeout": round(break_timeout, 1),
                    }, cap=min(15.0, remaining))
                    if not br.ok:
                        failures += 1
                        errors.append(f"break {list(pos)}: {br.error}")
                        self._bad_trunks[x, z] = time.monotonic() + 35
                        if br.kind in ('timeout', 'connection', 'busy'):
                            stop_reason = 'time_budget' if _now_remaining(self.deadline) <= .35 else br.kind
                            break
                        continue

                    logs += 1
                    summary["logs_collected"] = logs
                    remaining = _now_remaining(self.deadline)
                    if remaining > 0.8:
                        self._check_danger()
                        collect_radius = max(1.0, min(2.0, effective_radius))
                        co = self._call("collect", {"radius": float(collect_radius)}, cap=min(10.0, remaining))
                        if not co.ok:
                            warnings.append(f"collect: {co.error}")
            except MacroBudgetExceeded as exc:
                stop_reason = "time_budget"
                errors.append(str(exc))
            except DangerAbort as exc:
                return apply_danger(exc)

            if failures and logs == 0 and stop_reason == "count_reached":
                stop_reason = "all_attempts_failed"
            # Бюджет мог истечь внутри последнего downstream-вызова (таймаут).
            if logs < count and _now_remaining(self.deadline) <= 0.35:
                stop_reason = "time_budget"
            summary["stopped_reason"] = stop_reason
            summary["ok"] = logs > 0

            if _now_remaining(self.deadline) > 0.35:
                inv_after = self._call("inventory", {}, cap=10)
                if inv_after.ok and isinstance(inv_after.data, dict):
                    summary["items"] = _positive_delta(counts_before, inv_after.data.get("counts"))
                else:
                    warnings.append(f"final inventory failed: {inv_after.error}")
            else:
                warnings.append("final inventory skipped: time budget")
            if not summary["ok"]:
                summary["error"] = {
                    "no_more_logs": f"no {log_type} blocks found nearby",
                    "no_logs_within_radius": f"no {log_type} within macro radius {effective_radius:g} blocks",
                    "no_logs_found": "no logs found nearby",
                    "find_block_failed": "find_block failed",
                    "time_budget": f"macro time budget {self.budget:g}s exhausted",
                    "all_attempts_failed": "could not reach or break any candidate log",
                    "approach_surface_in_steps": "Ствол далеко. Подойди шагами по 4–6 блоков; проверь обрыв.",
                    "change_sector": "Два отказа — обойди или смени сектор.",
                }.get(stop_reason, stop_reason or "no logs collected")
            summary["errors"] = errors[-6:]
            summary["warnings"] = warnings[-4:]
            return summary
        except DangerAbort as exc:
            return apply_danger(exc)
        except MacroBudgetExceeded as exc:
            summary["stopped_reason"] = "time_budget"
            summary["error"] = str(exc)
            summary["ok"] = False
            summary["errors"] = errors[-6:]
            summary["warnings"] = warnings[-4:]
            return summary

    # --- длинный путь по коротким проверенным шагам ---
    def _travel(self, arguments: dict) -> dict:
        raw = [arguments.get(k) for k in ('x', 'y', 'z')]
        if not all(_valid_number(v) for v in raw):
            raise MacroValidation('x, y, z must be finite numbers')
        tx, ty, tz = (float(v) for v in raw)
        near = arguments.get('near', 1.5)
        if not _valid_number(near) or not .5 <= near <= 2.5:
            raise MacroValidation('near must be between 0.5 and 2.5')
        near = float(near)
        max_steps = _int_arg(arguments, 'max_steps', 12, 1, 24)
        summary: dict[str, Any] = {
            'ok': False, 'arrived': False, 'target': [tx, ty, tz], 'requested_steps': max_steps,
            'steps': 0, 'position': None, 'distance_before': None, 'distance_remaining': None,
            'stopped_reason': None, 'errors': [], 'warnings': [],
        }
        errors: list[str] = summary['errors']
        failures = 0
        stalled = 0
        last_distance = None
        # Target is the centre of the named block; stand adjacent/near, not inside a trunk.
        cx, cz = tx + .5, tz + .5
        try:
            while summary['steps'] < max_steps:
                self._check_danger()
                pos = self._known_pos
                if pos is None:
                    summary['error'] = 'no player position in state'
                    summary['stopped_reason'] = 'state_failed'
                    return summary
                summary['position'] = [round(v, 2) for v in pos]
                horizontal = math.hypot(cx - pos[0], cz - pos[2])
                summary['distance_remaining'] = round(horizontal, 2)
                if summary['distance_before'] is None:
                    summary['distance_before'] = round(horizontal, 2)
                vertical = abs(pos[1] - ty)
                if horizontal <= near + 0.1 and vertical <= 1.05:
                    summary['ok'] = True
                    summary['arrived'] = True
                    summary['stopped_reason'] = 'arrived'
                    return summary
                if horizontal <= near + 0.1:
                    summary['stopped_reason'] = 'height_mismatch'
                    summary['error'] = f'horizontally near, but feet y={pos[1]:.1f} vs target y={ty:g}'
                    return summary
                if _now_remaining(self.deadline) <= 0.8:
                    summary['stopped_reason'] = 'time_budget'
                    summary['error'] = f'macro time budget {self.budget:g}s exhausted'
                    return summary
                if last_distance is not None and horizontal >= last_distance - 0.6:
                    stalled += 1
                    if stalled >= 2:
                        summary['stopped_reason'] = 'stalled'
                        summary['error'] = 'position does not get closer to target'
                        return summary
                else:
                    stalled = 0
                last_distance = horizontal
                # Leave a two-block margin before the guard's Euclidean step limit: diagonal
                # rounding of floor coordinates must not turn a 12-block plan into 12.2.
                length = min(max(4.0, float(safety.STEP) - 2.0), max(1.0, horizontal))
                wx = math.floor(pos[0] + (cx - pos[0]) / horizontal * length)
                wz = math.floor(pos[2] + (cz - pos[2]) / horizontal * length)
                # Intermediate feet follow current floor; the guard probes the corridor and steps terrain.
                final_segment = math.hypot(cx - (wx + .5), cz - (wz + .5)) <= near + 1.5
                wy = math.floor(pos[1])
                if final_segment and -1 <= math.floor(ty) - wy <= 2:
                    wy = math.floor(ty)
                call = self._call('goto', dict(x=wx, y=wy, z=wz, near=min(near, 1.2), timeout=3), cap=6)
                summary['steps'] += 1
                if not call.ok:
                    failures += 1
                    errors.append(f'goto {wx},{wy},{wz}: {call.kind or "failed"}')
                    if failures >= 2 or call.kind in ('timeout', 'connection', 'busy', 'motion_cooldown', 'probe_failed'):
                        summary['stopped_reason'] = call.kind or 'path_failed'
                        summary['error'] = 'movement stopped: ' + (call.error or summary['stopped_reason'])
                        return summary
            summary['stopped_reason'] = 'max_steps'
            summary['error'] = f'not arrived after {max_steps} checked steps'
            return summary
        except DangerAbort as exc:
            summary.update(ok=False, arrived=False, aborted='danger', error=f'danger: {exc}',
                           danger=exc.details, stopped_reason='danger')
            return summary
        except MacroBudgetExceeded as exc:
            summary.update(ok=False, arrived=False, error=str(exc), stopped_reason='time_budget')
            return summary

    # --- непрерывная безопасная лестница вниз до булыжника ---
    def _dig_stairs(self, arguments: dict) -> dict:
        cobble_target = _int_arg(arguments, 'cobble', 3, 1, 16)
        max_steps = _int_arg(arguments, 'max_steps', 6, 1, 12)
        direction = str(arguments.get('direction') or 'auto').strip().lower()
        directions = {'north': (0, -1), 'south': (0, 1), 'east': (1, 0), 'west': (-1, 0)}
        if direction != 'auto' and direction not in directions:
            raise MacroValidation('direction must be auto/north/south/east/west')
        summary: dict[str, Any] = {
            'ok': False, 'steps': 0, 'blocks': 0, 'cobblestone_gained': 0,
            'target_cobble': cobble_target, 'position': None, 'direction': None,
            'stopped_reason': None, 'errors': [], 'warnings': [],
        }
        errors: list[str] = summary['errors']
        try:
            st = self._call('state', {}, cap=8)
            parsed = _parse_state_data(st.data if st.ok else None)
            if not st.ok or parsed['screen'] != 'playing' or parsed['position'] is None:
                summary.update(stopped_reason='state_failed', error='no playing state with position')
                return summary
            held = safety.item(parsed.get('held') or '')
            if not held.endswith('_pickaxe'):
                summary.update(stopped_reason='need_pickaxe',
                               error='Возьми кирку в руку: без неё камень не даст булыжник.')
                return summary
            if direction == 'auto':
                yaw = parsed.get('yaw')
                if yaw is None:
                    dx, dz = 1, 0
                else:
                    a = (float(yaw) + 360.0) % 360.0
                    dx, dz = ((-1, 0) if 45 <= a < 135 else (0, -1) if 135 <= a < 225
                              else (0, 1) if 225 <= a < 315 else (1, 0))
            else:
                dx, dz = directions[direction]
            summary['direction'] = [dx, dz]
            guard = getattr(self.downstream, 'guard', None)
            site = guard.site if hasattr(guard, 'site') else None

            def site_snap():
                try:
                    return site.snapshot() if site is not None else None
                except Exception:
                    return None

            base_snap = site_snap()
            if base_snap and base_snap.get('kind') == 'dig':
                b_start, b_edge = base_snap.get('start'), base_snap.get('edge')
                if (isinstance(b_start, (list, tuple)) and isinstance(b_edge, (list, tuple))
                        and b_start != b_edge):
                    if b_edge[0] != b_start[0]:
                        dx, dz = (1 if b_edge[0] > b_start[0] else -1), 0
                    elif b_edge[2] != b_start[2]:
                        dx, dz = 0, (1 if b_edge[2] > b_start[2] else -1)
                    summary['direction'] = [dx, dz]
            inv = self._call('inventory', {}, cap=8)
            if not inv.ok or not isinstance(inv.data, dict) or not isinstance(inv.data.get('counts'), dict):
                summary.update(stopped_reason='inventory_failed', error='cannot read inventory before digging')
                return summary
            cobble_before = _count_of(inv.data.get('counts'), 'cobblestone')
            while summary['steps'] < max_steps:
                self._check_danger()
                pos = self._known_pos
                if pos is None:
                    summary.update(stopped_reason='state_failed', error='position lost')
                    return summary
                summary['position'] = [round(v, 2) for v in pos]
                if _now_remaining(self.deadline) <= 0.8:
                    summary.update(stopped_reason='time_budget', error='macro time budget exhausted')
                    break
                fx, fz, fy = math.floor(pos[0]), math.floor(pos[2]), math.floor(pos[1])
                snap_now = site_snap()
                if (snap_now and snap_now.get('kind') == 'dig' and snap_now.get('edge') != snap_now.get('start')):
                    ex, ey, ez = (math.floor(v) for v in snap_now['edge'])
                    # Resume exactly at the saved stair edge: body at edge level, floor one below.
                    if summary['steps'] == 0 and summary['blocks'] == 0 and (
                            abs(pos[0] - ex) > 1.5 or abs(pos[1] - ey) > 1.5 or abs(pos[2] - ez) > 1.5):
                        g = self._call('goto', {'x': ex, 'y': ey, 'z': ez, 'near': 0.6, 'timeout': 3}, cap=6)
                        if not g.ok:
                            summary.update(stopped_reason=g.kind or 'goto_failed',
                                           error=f'cannot return to stair edge: {g.error or g.kind}')
                            break
                        self._check_danger()
                        pos = self._known_pos or pos
                        fx, fz, fy = math.floor(pos[0]), math.floor(pos[2]), math.floor(pos[1])
                    tx, ty, tz = ex + dx, ey - 1, ez + dz
                    body_y = ey
                else:
                    tx, ty, tz = fx + dx, fy - 1, fz + dz
                    body_y = fy
                # The opened step needs both body cell (current feet level) and lower floor cell.
                step_ready = True
                for label, bx, by, bz in (('body', tx, body_y, tz), ('step', tx, ty, tz)):
                    cell = self._call('block', {'x': bx, 'y': by, 'z': bz}, cap=1.5)
                    if not cell.ok or not isinstance(cell.data, dict) or cell.data.get('loaded') is not True:
                        summary.update(stopped_reason='block_unknown', error=f'{label} target is not loaded')
                        step_ready = False
                        break
                    material = safety.item(cell.data.get('block'))
                    if material in safety.AIR:
                        continue
                    if label == 'step':
                        under = self._call('block', {'x': bx, 'y': by - 1, 'z': bz}, cap=1.2)
                        if (not under.ok or not isinstance(under.data, dict)
                                or under.data.get('loaded') is not True
                                or not safety.safe_floor(safety.item(under.data.get('block')))):
                            summary.update(stopped_reason='unsafe_ground',
                                           error='под ступенью нет твёрдой опоры (провал/дыра/жидкость)')
                            step_ready = False
                            break
                    if material not in DIGGABLE:
                        summary['blocked_by'] = material
                        summary.update(stopped_reason='unsafe_block',
                                       error=f'step blocked by {material}; choose another direction or dig manually')
                        step_ready = False
                        break
                    br = self._call('break', {'x': bx, 'y': by, 'z': bz, 'timeout': 3}, cap=7)
                    if not br.ok:
                        errors.append(f'break {bx},{by},{bz}: {br.kind or "failed"}')
                        summary.update(stopped_reason=br.kind or 'break_failed',
                                       error=f'cannot break {label} block: {br.error or br.kind}')
                        step_ready = False
                        break
                    summary['blocks'] += 1
                    if _now_remaining(self.deadline) > 0.7:
                        co = self._call('collect', {'radius': 1.5}, cap=6)
                        if not co.ok:
                            summary['warnings'].append(f'collect: {co.error}')
                if not step_ready:
                    break
                if _now_remaining(self.deadline) <= 0.6:
                    summary.update(stopped_reason='time_budget', error='macro time budget exhausted')
                    break
                go = self._call('goto', {'x': tx, 'y': ty, 'z': tz, 'near': 0.6, 'timeout': 3}, cap=7)
                if not go.ok:
                    errors.append(f'goto {tx},{ty},{tz}: {go.kind or "failed"}')
                    summary.update(stopped_reason=go.kind or 'goto_failed',
                                   error=f'cannot enter stair step: {go.error or go.kind}')
                    break
                summary['steps'] += 1
                self._check_danger()
                inv_after = self._call('inventory', {}, cap=8)
                if inv_after.ok and isinstance(inv_after.data, dict):
                    gained = max(0, _count_of(inv_after.data.get('counts'), 'cobblestone') - cobble_before)
                    summary['cobblestone_gained'] = gained
                if summary['cobblestone_gained'] >= cobble_target:
                    summary['ok'] = True
                    summary['stopped_reason'] = 'cobble_ready'
                    return summary
            else:
                summary['stopped_reason'] = 'max_steps'
            summary['ok'] = summary['steps'] > 0 or summary['blocks'] > 0
            if not summary['ok']:
                summary['error'] = (summary.get('error') or f'no stair progress; '
                                    f'cobble {summary["cobblestone_gained"]}/{cobble_target}')
            return summary
        except DangerAbort as exc:
            summary.update(ok=summary['steps'] > 0, aborted='danger', error=f'danger: {exc}',
                           danger=exc.details, stopped_reason='danger')
            return summary
        except MacroBudgetExceeded as exc:
            summary.update(ok=summary['steps'] > 0, error=str(exc), stopped_reason='time_budget')
            return summary

    # --- крафт через серверный !craft ---
    def _craft_once(self, item: str, count: int) -> dict:
        try:
            last_seq: Optional[int] = None
            baseline_count: Optional[int] = None
            ev = self._call("events", {"limit": 1}, cap=8)
            if ev.ok and isinstance(ev.data, dict) and type(ev.data.get("last")) is int:
                last_seq = ev.data["last"]
            else:
                ms = self._call("messages", {"n": 20}, cap=8)
                if not ms.ok:
                    return {"ok": False, "error": f"messages failed: {ms.error}", "kind": ms.kind}
                baseline_count = self._count_craft_lines(ms.data)

            chat = self._call("chat", {"text": f"!craft {item} {count}"}, cap=8)
            if not chat.ok:
                return {"ok": False, "error": f"chat failed: {chat.error}", "kind": chat.kind}

            poll_deadline = min(time.monotonic() + self.craft_wait, self.deadline - 0.2)
            reply: Optional[str] = None
            while True:
                if last_seq is not None:
                    poll = self._call("events", {"since": last_seq}, cap=6)
                    if poll.ok and isinstance(poll.data, dict):
                        events = poll.data.get("events")
                        if isinstance(events, list):
                            for event in events:
                                if isinstance(event, dict) and event.get("event") == "chat":
                                    text = event.get("text")
                                    if isinstance(text, str) and text.lstrip().startswith("[craft]"):
                                        reply = text.lstrip()
                                        break
                else:
                    poll = self._call("messages", {"n": 20}, cap=6)
                    if poll.ok:
                        lines = self._chat_lines(poll.data)
                        craft_lines = [line.lstrip() for line in lines if line.lstrip().startswith("[craft]")]
                        if baseline_count is not None and len(craft_lines) > baseline_count and craft_lines:
                            reply = craft_lines[0]
                if reply is not None:
                    break
                now = time.monotonic()
                if now + 0.15 >= poll_deadline:
                    break
                time.sleep(min(0.15, max(0.0, poll_deadline - now)))
            if reply is None:
                return {"ok": False, "error": f"no [craft] reply within {self.craft_wait:g}s",
                        "kind": "timeout"}
            return self._parse_craft_reply(reply)
        except MacroBudgetExceeded as exc:
            return {"ok": False, "error": str(exc), "kind": "timeout"}

    @staticmethod
    def _chat_lines(data: Any) -> list[str]:
        if isinstance(data, dict) and isinstance(data.get("chat"), list):
            return [line for line in data["chat"] if isinstance(line, str)]
        return []

    @classmethod
    def _count_craft_lines(cls, data: Any) -> int:
        return sum(1 for line in cls._chat_lines(data) if line.lstrip().startswith("[craft]"))

    @staticmethod
    def _parse_craft_reply(reply: str) -> dict:
        text = reply.lstrip()
        if not text.startswith("[craft]"):
            return {"ok": False, "reply": text, "error": "unexpected craft reply", "kind": "state"}
        if text.startswith("[craft] crafted"):
            match = re.match(r"^\[craft\] crafted\s+(\d+)x\s+(\S+)", text)
            out: dict[str, Any] = {"ok": True, "reply": text, "error": None}
            if match:
                out["crafted"] = int(match.group(1))
                out["crafted_item"] = match.group(2)
            return out
        msg = text[len("[craft]"):].strip()
        return {"ok": False, "reply": text, "error": msg or "craft failed", "kind": "state"}

    def _craft_tool(self, arguments: dict) -> dict:
        if "item" not in arguments:
            raise MacroValidation("item is required")
        item = _item_id(arguments.get("item"), "item")
        if item in BANNED_CRAFT_ITEMS:
            raise MacroValidation(f"crafting {item} is banned by rules")
        count = _int_arg(arguments, "count", 1, 1, MAX_CRAFT_COUNT)
        result = self._craft_once(item, count)
        summary: dict[str, Any] = {
            "ok": bool(result.get("ok")), "item": item, "count": count,
            "reply": result.get("reply"),
        }
        if result.get("crafted") is not None:
            summary["crafted"] = result["crafted"]
        if result.get("crafted_item"):
            summary["crafted_item"] = result["crafted_item"]
        if not summary["ok"]:
            summary["error"] = result.get("error") or "craft failed"
            if result.get("kind"):
                summary["kind"] = result["kind"]
        return summary

    def _make_basic_tools(self, arguments: dict) -> dict:
        include_axe = _bool_arg(arguments, "include_axe", True)
        include_sword = _bool_arg(arguments, "include_sword", True)
        try:
            inv = self._call("inventory", {}, cap=12)
        except MacroBudgetExceeded as exc:
            return {"ok": False, "error": str(exc), "results": [], "stopped_reason": "time_budget"}
        if not inv.ok or not isinstance(inv.data, dict):
            return {"ok": False, "error": f"inventory failed: {inv.error or 'bad reply'}", "results": []}
        counts = inv.data.get("counts")
        wanted = ["wooden_pickaxe"]
        if include_axe:
            wanted.append("wooden_axe")
        if include_sword:
            wanted.append("wooden_sword")

        results: list[dict] = []
        ok_all = True
        try:
            nearby, table_error = self._crafting_table_nearby()
            if nearby is None:
                return {
                    "ok": False,
                    "results": [],
                    "error": f"cannot verify crafting table: {table_error}",
                    "stopped_reason": "table_check_failed",
                }
            carried = _count_of(counts, 'crafting_table')
            if carried:
                results.append({'item': 'crafting_table', 'status': 'already_have', 'count': carried})
            if not nearby:
                placement = bool(carried and not table_error)
                return {'ok': False, 'results': results, 'needs_table_placement': placement,
                        'stopped_reason': 'needs_table_placement' if placement else 'need_common_table',
                        'error': table_error or 'Используй общий верстак. За установку отвечает зодчий.'}
            for index, item in enumerate(wanted):
                # Danger между шагами: перед каждым следующим крафтом.
                self._check_danger()
                have = sum(v for k, v in (counts or {}).items()
                           if k.endswith(item.removeprefix('wooden')) and type(v) is int)
                if have > 0:
                    results.append({"item": item, "status": "already_have", "count": have})
                    continue
                res = self._craft_once(item, 1)
                entry: dict[str, Any] = {"item": item}
                if res.get("ok"):
                    entry.update({"status": "crafted", "reply": res.get("reply")})
                    if res.get("crafted") is not None:
                        entry["crafted"] = res["crafted"]
                    if res.get("crafted_item"):
                        entry["crafted_item"] = res["crafted_item"]
                else:
                    entry.update({"status": "failed", "reply": res.get("reply"),
                                  "error": res.get("error") or "craft failed"})
                    if res.get("kind"):
                        entry["kind"] = res["kind"]
                    ok_all = False
                results.append(entry)
                if not res.get("ok"):
                    for rest in wanted[index + 1:]:
                        if _count_of(counts, rest) > 0:
                            results.append({"item": rest, "status": "already_have",
                                            "count": _count_of(counts, rest)})
                        else:
                            results.append({"item": rest, "status": "skipped",
                                            "reason": "previous step failed"})
                    break
        except DangerAbort as exc:
            return {"ok": False, "results": results, "aborted": "danger",
                    "error": f"danger: {exc}", "danger": exc.details}
        summary: dict[str, Any] = {"ok": ok_all, "results": results}
        if not ok_all:
            failed = next((r for r in results if r.get("status") == "failed"), None)
            summary["error"] = (failed or {}).get("error") or "some tools were not crafted"
        return summary


def _modern_frame(result: dict, params: dict, server_info: Optional[dict]) -> dict:
    meta = params.get("_meta") if isinstance(params, dict) else None
    if isinstance(meta, dict) and VERSION_KEY in meta:
        result["resultType"] = "complete"
        out_meta = result.get("_meta") if isinstance(result.get("_meta"), dict) else {}
        if not out_meta.get(SERVER_INFO_KEY):
            out_meta[SERVER_INFO_KEY] = server_info or {"name": "horizon-ctl-macros", "version": "proxy"}
        result["_meta"] = out_meta
    return result


def _emit(message: dict) -> None:
    sys.stdout.write(json.dumps(message, ensure_ascii=False, separators=(",", ":")) + "\n")
    sys.stdout.flush()


def _rpc_error(mid: Any, code: int, message: str, data: Optional[dict] = None) -> dict:
    err: dict[str, Any] = {"code": code, "message": message}
    if data:
        err["data"] = data
    return {"jsonrpc": "2.0", "id": mid, "error": err}


def _forward(downstream: Downstream, msg: dict, timeout: float) -> dict:
    reply = downstream.request(msg, timeout=timeout)
    reply["id"] = msg.get("id")
    return reply


def run_proxy(downstream: Downstream, allow_macros: bool, call_timeout: float,
              macro_budget: float, craft_wait: float,
              macro_radius: float = DEFAULT_MACRO_RADIUS,
              danger_health: float = DEFAULT_DANGER_HEALTH,
              danger_radius: float = DEFAULT_DANGER_RADIUS) -> int:
    runner = MacroRunner(downstream, budget=macro_budget, craft_wait=craft_wait,
                         macro_radius=macro_radius, danger_health=danger_health,
                         danger_radius=danger_radius)
    failed_targets = FailedTargetGate()
    server_info: Optional[dict] = None
    try:
        for raw_line in sys.stdin:
            line = raw_line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except ValueError as exc:
                _emit(_rpc_error(None, -32700, f"Parse error: {exc}"))
                continue
            if not isinstance(msg, dict):
                _emit(_rpc_error(None, -32600, "Invalid Request"))
                continue
            mid = msg.get("id")
            method = msg.get("method")
            if msg.get("jsonrpc") != "2.0" or not isinstance(method, str):
                _emit(_rpc_error(mid, -32600, "Invalid Request"))
                continue
            params = msg.get("params")
            if params is None:
                params = {}
            if not isinstance(params, dict):
                _emit(_rpc_error(mid, -32600, "Invalid Request"))
                continue

            # Уведомления (без id) просто пересылаем дочернему серверу.
            if mid is None:
                try:
                    downstream.notify(msg)
                except DownstreamError:
                    pass
                continue

            try:
                if method == "tools/list":
                    reply = _forward(downstream, msg, call_timeout)
                    if "error" not in reply:
                        result = reply.get("result")
                        if isinstance(result, dict) and isinstance(result.get("tools"), list):
                            tools = [
                                t for t in result["tools"]
                                if isinstance(t, dict) and t.get("name") in ALLOWED_TOOLS
                            ]
                            if allow_macros:
                                tools.extend(MACRO_TOOL_DEFS)
                            new_result = dict(result)
                            new_result["tools"] = tools
                            reply["result"] = new_result
                            meta = new_result.get("_meta")
                            if isinstance(meta, dict) and isinstance(meta.get(SERVER_INFO_KEY), dict):
                                server_info = meta[SERVER_INFO_KEY]
                        _emit(reply)
                    else:
                        _emit(reply)
                elif method == "initialize":
                    reply = _forward(downstream, msg, call_timeout)
                    if "error" not in reply:
                        result = reply.get("result")
                        if isinstance(result, dict) and isinstance(result.get("serverInfo"), dict):
                            server_info = result["serverInfo"]
                    _emit(reply)
                elif method == "tools/call":
                    name = params.get("name")
                    if not isinstance(name, str) or not name:
                        _emit(_rpc_error(mid, -32602, "name is required"))
                        continue
                    if name in MACRO_TOOL_NAMES:
                        if not allow_macros:
                            _emit(_rpc_error(mid, -32602, f"Unknown tool {name}"))
                            continue
                        arguments = params.get("arguments", {})
                        if arguments is None:
                            arguments = {}
                        if not isinstance(arguments, dict):
                            _emit(_rpc_error(mid, -32602, "arguments must be an object"))
                            continue
                        summary = runner.run(name, arguments)
                        downstream._read_counts.clear()  # a macro performs actions; observation streak resets
                        result = {
                            "content": [{
                                "type": "text",
                                "text": json.dumps(summary, ensure_ascii=False, separators=(",", ":")),
                            }],
                            "isError": not bool(summary.get("ok")),
                        }
                        result = _modern_frame(result, params, server_info)
                        _emit({"jsonrpc": "2.0", "id": mid, "result": result})
                    elif name in ALLOWED_TOOLS:
                        arguments = params.get("arguments", {})
                        blocked = failed_targets.before(name, arguments)
                        if blocked is not None:
                            downstream.record_local_failure(name)
                            result = {
                                "content": [{
                                    "type": "text",
                                    "text": json.dumps(blocked, ensure_ascii=False, separators=(",", ":")),
                                }],
                                "isError": True,
                            }
                            result = _modern_frame(result, params, server_info)
                            _emit({"jsonrpc": "2.0", "id": mid, "result": result})
                            continue
                        if name == "place":
                            duplicate = _duplicate_station_blocked(downstream, arguments, call_timeout)
                            if duplicate is not None:
                                downstream.record_local_failure("place")
                                local = {
                                    "content": [{
                                        "type": "text",
                                        "text": json.dumps(duplicate, ensure_ascii=False, separators=(",", ":")),
                                    }],
                                    "isError": True,
                                }
                                local = _modern_frame(local, params, server_info)
                                _emit({"jsonrpc": "2.0", "id": mid, "result": local})
                                continue
                        send_msg = msg
                        if name == "interact":
                            adjusted = _door_interact_arguments(downstream, arguments, call_timeout)
                            if adjusted is not arguments:
                                send_msg = dict(msg)
                                send_params = dict(params)
                                send_params["arguments"] = adjusted
                                send_msg["params"] = send_params
                        reply = downstream.forward_tool_call(send_msg, name, min(call_timeout, TOOL_TIMEOUT_CAPS.get(name, call_timeout)))
                        failed_targets.after(name, arguments, reply)
                        _emit(reply)
                    else:
                        _emit(_rpc_error(mid, -32602, f"Unknown tool {name}"))
                else:
                    reply = _forward(downstream, msg, call_timeout)
                    _emit(reply)
            except DownstreamTimeout as exc:
                # _checked_request already sent stop out of band, also for macro steps.
                if method == 'tools/call':
                    failed_targets.after(name, params.get('arguments'), {'error': {'message': 'timeout'}})
                _emit(_rpc_error(mid, -32603, str(exc), {"kind": "timeout"}))
            except DownstreamError as exc:
                _emit(_rpc_error(mid, -32603, str(exc), {"kind": "connection"}))
            except Exception as exc:  # noqa: BLE001 - прокси не должен падать от одного запроса
                _emit(_rpc_error(mid, -32603, f"proxy error: {type(exc).__name__}: {exc}"))
    finally:
        downstream.close()
    return 0


def _standalone_json(downstream: Downstream, payload: str, budget: float, craft_wait: float,
                     macro_radius: float = DEFAULT_MACRO_RADIUS,
                     danger_health: float = DEFAULT_DANGER_HEALTH,
                     danger_radius: float = DEFAULT_DANGER_RADIUS) -> int:
    try:
        obj = json.loads(payload)
    except ValueError as exc:
        print(json.dumps({"ok": False, "error": f"invalid --json: {exc}"}, ensure_ascii=False))
        return 2
    if not isinstance(obj, dict):
        print(json.dumps({"ok": False, "error": "--json must be an object"}, ensure_ascii=False))
        return 2
    name = obj.get("macro") or obj.get("name")
    arguments = obj.get("arguments")
    if arguments is None:
        arguments = {k: v for k, v in obj.items() if k not in ("macro", "name", "arguments")}
    if not isinstance(name, str) or name not in MACRO_TOOL_NAMES:
        print(json.dumps({"ok": False, "error": f"unknown macro: {name!r}; expected one of {list(MACRO_TOOL_NAMES)}"},
                         ensure_ascii=False))
        return 2
    runner = MacroRunner(downstream, budget=budget, craft_wait=craft_wait,
                         macro_radius=macro_radius, danger_health=danger_health,
                         danger_radius=danger_radius)
    summary = runner.run(name, arguments)
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0 if summary.get("ok") else 1


def main(argv: Optional[list[str]] = None) -> int:
    for stream, errors in ((sys.stdin, "replace"), (sys.stdout, "strict"), (sys.stderr, "replace")):
        try:
            stream.reconfigure(encoding="utf-8", errors=errors)  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--ctl", default=os.environ.get("AW_CTL") or str(DEFAULT_CTL),
                        help="path to horizon-ctl (or a .py fake for tests)")
    parser.add_argument("--socket", default=os.environ.get("AW_SOCKET"),
                        help="agent control socket (or AW_SOCKET)")
    parser.add_argument("--allow-macros", action="store_true",
                        help="add macro_* tools to tools/list and allow calling them")
    parser.add_argument("--timeout", type=float, default=DEFAULT_TIMEOUT_S,
                        help=f"per-call downstream timeout, seconds (default {DEFAULT_TIMEOUT_S:g})")
    parser.add_argument("--macro-budget", type=float, default=DEFAULT_MACRO_BUDGET_S,
                        help=f"total macro execution budget, seconds (default {DEFAULT_MACRO_BUDGET_S:g})")
    parser.add_argument("--craft-wait", type=float, default=DEFAULT_CRAFT_WAIT_S,
                        help=f"how long to wait for a [craft] reply, seconds (default {DEFAULT_CRAFT_WAIT_S:g})")
    parser.add_argument("--macro-radius", type=float, default=DEFAULT_MACRO_RADIUS,
                        help=f"max search/target distance for macros, blocks, 1..64 "
                             f"(default {DEFAULT_MACRO_RADIUS:g})")
    parser.add_argument("--danger-health", type=float, default=DEFAULT_DANGER_HEALTH,
                        help=f"abort macros when health is below this, 0 disables low-health check "
                             f"(default {DEFAULT_DANGER_HEALTH:g})")
    parser.add_argument("--danger-radius", type=float, default=DEFAULT_DANGER_RADIUS,
                        help=f"entities radius checked for hostiles before/between macro steps, "
                             f"0 disables (default {DEFAULT_DANGER_RADIUS:g})")
    parser.add_argument('--status-file', help='Referee phase/bed_pos. Missing status defaults to peace.')
    parser.add_argument('--coord-file', default=os.environ.get('AW_COORD_FILE'),
                        help='Shared team work-site claim JSON (one dig site per team). Optional.')
    parser.add_argument("--trace-file", default=os.environ.get("AW_TRACE_FILE"),
                        help="append JSONL timing records of downstream tools/call to this file "
                             "(or AW_TRACE_FILE); arguments and outputs are never logged")
    parser.add_argument("--agent", default=os.environ.get("AW_AGENT"),
                        help="AgentNN written to trace records (or AW_AGENT; inferred from agentNN.sock)")
    parser.add_argument("--json", metavar="JSON", default=None,
                        help="standalone one-shot macro instead of MCP stdio; e.g. "
                             "'{\"macro\":\"macro_craft\",\"arguments\":{\"item\":\"stick\",\"count\":2}}'")
    args = parser.parse_args(argv)
    if not args.socket:
        parser.error("--socket is required (or set AW_SOCKET)")
    agent = _infer_agent(args.socket, args.agent)
    try:
        downstream = Downstream(args.ctl, args.socket, timeout=args.timeout,
                                 trace_file=args.trace_file, agent=agent, status_file=args.status_file,
                                 danger_health=args.danger_health, coord_file=args.coord_file)
    except DownstreamError as exc:
        print(f"agent-macros: {exc}", file=sys.stderr)
        return 2
    try:
        if args.json is not None:
            return _standalone_json(downstream, args.json, args.macro_budget, args.craft_wait,
                                    macro_radius=args.macro_radius,
                                    danger_health=args.danger_health,
                                    danger_radius=args.danger_radius)
        return run_proxy(downstream, args.allow_macros, args.timeout, args.macro_budget, args.craft_wait,
                         macro_radius=args.macro_radius, danger_health=args.danger_health,
                         danger_radius=args.danger_radius)
    finally:
        downstream.close()


# ---------------------------------------------------------------------------
# Тесты: фейковый horizon-ctl (Python-скрипт), stdio MCP-клиент, реальные сабпроцессы.
# ---------------------------------------------------------------------------

FAKE_HORIZON_CTL = r'''#!/usr/bin/env python3
import json, os, sys, time
MODE = os.environ.get("FAKE_MODE", "")
TRACE = os.environ.get("FAKE_TRACE")
ALLOWED = __ALLOWED__
FORBIDDEN = ["quit", "launch", "give", "setblock", "camera", "screenshot", "world_delete"]
world = [[int(os.environ.get("FAKE_LOG_X", "10")) + i, 64, 0]
         for i in range(int(os.environ.get("FAKE_LOGS", "6")))]
inventory = {"minecraft:oak_log": 0}
if os.environ.get("FAKE_INV"):
    inventory = json.loads(os.environ["FAKE_INV"])
events = []
seq = 0
HOSTILE_START = os.environ.get("FAKE_HOSTILE", "")
hostile_active = HOSTILE_START
HOSTILE_AFTER = os.environ.get("FAKE_HOSTILE_AFTER_BREAK") == "1"
HOSTILE_DISTANCE = float(os.environ.get("FAKE_HOSTILE_DISTANCE", "2.5"))
FAKE_MOVE = os.environ.get("FAKE_GOTO_MOVE") == "1"
player_pos = [0.5, float(os.environ.get("FAKE_Y", "64")), 0.5]
dug = set()

def trace(name, args):
    if TRACE:
        with open(TRACE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": name, "args": args}) + "\n")

if sys.argv[-1] == 'stop':
    trace('stop', {})
    raise SystemExit(0)

def text_result(obj, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(obj)}], "isError": is_error}

def handle_call(name, args):
    global inventory, events, seq, hostile_active, player_pos
    trace(name, args)
    if name == "state":
        health = float(os.environ.get("FAKE_HEALTH", "20"))
        dead = health <= 0 or os.environ.get("FAKE_DEAD") == "1"
        return text_result({"screen": "dead" if dead else "playing", "held": {"item": os.environ.get('FAKE_HELD')}, "player": {
            "position": list(player_pos), "block_pos": [int(player_pos[0]), int(player_pos[1]), int(player_pos[2])],
            "health": health, "dead": dead}})
    if name == "entities":
        radius = args.get("radius", 32)
        ents = []
        if hostile_active:
            ents.append({"id": 99, "kind": "mob", "type": hostile_active,
                         "pos": [HOSTILE_DISTANCE, 64.0, 0.0],
                         "distance": HOSTILE_DISTANCE, "health": 20})
        return text_result({"entities": ents, "radius": radius, "type": None,
                            "tracked": {"mobs": len(ents), "items": 0, "orbs": 0},
                            "loaded_chunks": 1})
    if name == "inventory":
        return text_result({"selected": 1, "held": None, "counts": dict(inventory), 'hotbar': [{'item':'minecraft:crafting_table'}]})
    if name == "find_block":
        block = str(args.get("block", "")).removeprefix("minecraft:")
        nearest = []
        if block == "crafting_table" and os.environ.get("FAKE_TABLE_NEAR") == "1":
            nearest = [{"pos": [0, 64, 1], "distance": 1.0}]
        elif block == "oak_log":
            kept = [p for p in world if p is not None]
            nearest = [{"pos": p, "distance": float(i + 1)} for i, p in enumerate(kept)]
            if MODE in ('deep_only', 'mixed'):
                nearest = [{'pos': [1, 29, 0], 'distance': 36}] + (nearest if MODE == 'mixed' else [])
        return text_result({"block": block, "count": len(nearest), "nearest": nearest})
    if name == "goto":
        if MODE == 'hang_goto':
            time.sleep(1)
        if FAKE_MOVE:
            player_pos[0], player_pos[2] = float(args.get("x", player_pos[0])), float(args.get("z", player_pos[2]))
            player_pos[1] = float(args.get("y", player_pos[1]))
            block_at = [int(args.get("x", player_pos[0])), 64, int(args.get("z", player_pos[2]))]
            if block_at in world:
                world[world.index(block_at)] = None
        return text_result({"ok": True, "arrived": True,
                            "position": [args.get("x", player_pos[0]), player_pos[1], args.get("z", player_pos[2])],
                            "target": [args.get("x"), args.get("y"), args.get("z")]})
    if name == "look_at":
        return text_result({"ok": True, "yaw": 0.0, "pitch": 0.0})
    if name == "break":
        if MODE == 'dig' and args['y'] == 63:
            return text_result({'ok':True, 'block_before':'minecraft:stone', 'picked_up':{'minecraft:cobblestone':1}})
        if MODE == "hang_break":
            time.sleep(float(os.environ.get("FAKE_HANG_S", "3.0")))
        pos = [args.get("x"), args.get("y"), args.get("z")]
        if FAKE_MOVE and pos not in world and pos[1] < 64 and tuple(pos) not in dug:
            dug.add(tuple(pos))
            inventory["minecraft:cobblestone"] = inventory.get("minecraft:cobblestone", 0) + 1
            return text_result({"ok": True, "block_before": "minecraft:stone", "block": "air",
                                "picked_up": {"minecraft:cobblestone": 1}, "held": None})
        if pos in world:
            world[world.index(pos)] = None
            inventory["minecraft:oak_log"] = inventory.get("minecraft:oak_log", 0) + 1
            if HOSTILE_AFTER and not hostile_active:
                hostile_active = HOSTILE_START or "minecraft:zombie"
            return text_result({"ok": True, "block_before": "oak_log", "block": "air",
                                "drops": {"oak_log": 1},
                                "picked_up": {"minecraft:oak_log": 1}, "held": None})
        return text_result({"error": "there is no block", "kind": "state"}, True)
    if name == "collect":
        return text_result({"ok": True, "inventory_change": {}, "left": []})
    if name == "chat":
        text = str(args.get("text", ""))
        if text.startswith("!craft "):
            parts = text.split()
            item = parts[1] if len(parts) > 1 else ""
            count = parts[2] if len(parts) > 2 else "1"
            reply = None
            if MODE == "no_craft_reply":
                pass
            elif item in ("tnt", "end_crystal", "tnt_minecart"):
                reply = "[craft] banned by rules: minecraft:" + item
            elif item == "diamond_pickaxe":
                reply = "[craft] not enough ingredients for diamond_pickaxe"
            elif item == "crafting_table":
                inventory["minecraft:crafting_table"] = inventory.get("minecraft:crafting_table", 0) + 1
                reply = "[craft] crafted 1x crafting_table"
            elif item == "wooden_pickaxe":
                inventory["minecraft:wooden_pickaxe"] = inventory.get("minecraft:wooden_pickaxe", 0) + 1
                reply = "[craft] crafted 1x wooden_pickaxe"
            elif item == "wooden_axe":
                inventory["minecraft:wooden_axe"] = inventory.get("minecraft:wooden_axe", 0) + 1
                reply = "[craft] crafted 1x wooden_axe"
            elif item == "wooden_sword":
                inventory["minecraft:wooden_sword"] = inventory.get("minecraft:wooden_sword", 0) + 1
                reply = "[craft] crafted 1x wooden_sword"
            elif item in ("stick", "oak_planks"):
                n = int(count) if count.isdigit() else 1
                key = "minecraft:" + item
                inventory[key] = inventory.get(key, 0) + 4 * n
                reply = "[craft] crafted %dx %s%s" % (4 * n, item, (" (%d crafts)" % n) if n != 1 else "")
            else:
                reply = "[craft] not enough ingredients for " + item
            if reply is not None:
                seq += 1
                events.append({"seq": seq, "event": "chat", "text": reply})
        return text_result({"ok": True})
    if name == "events":
        since = args.get("since", 0) or 0
        limit = args.get("limit")
        sel = [e for e in events if e["seq"] > int(since)]
        if isinstance(limit, int) and limit >= 0:
            sel = sel[-limit:] if limit else []
        return text_result({"events": sel, "last": seq, "skipped": 0})
    if name == "messages":
        lines = [e["text"] for e in reversed(events)] or ["<Agent02> hi"]
        return text_result({"chat": lines[:int(args.get("n", 20))], "order": "newest first"})
    if name == "block":
        half = os.environ.get("FAKE_DOOR_HALF", "")
        if half:
            return text_result({"pos": [args.get("x"), args.get("y"), args.get("z")],
                                "block": "minecraft:oak_door", "properties": {"half": half}})
        pos = [args['x'], args['y'], args['z']]
        block = 'oak_log' if pos in world else 'stone' if pos[1] < 64 else 'air'
        if tuple(pos) in dug:
            block = 'air'
        if MODE == 'target_block' and pos[0] == 5 and pos[2] == 0 and pos[1] >= 63:
            block = 'oak_log'
        if MODE == 'gap' and pos[0] == 4:
            block = 'air'
        return text_result({'pos': pos, 'loaded': True, 'block': 'minecraft:' + block})
    if name == 'place':
        return text_result({'ok': True})
    if name == "interact":
        return text_result({"ok": True, "pos": [args.get("x"), args.get("y"), args.get("z")],
                            "changed": False})
    return text_result({"error": "forbidden tool executed: " + name}, True)

for line in sys.stdin:
    line = line.strip()
    if not line:
        continue
    try:
        msg = json.loads(line)
    except ValueError:
        continue
    mid = msg.get("id")
    method = msg.get("method")
    params = msg.get("params") or {}
    if mid is None:
        continue
    if method == "initialize":
        reply = {"jsonrpc": "2.0", "id": mid, "result": {
            "protocolVersion": "2025-06-18", "capabilities": {"tools": {}},
            "serverInfo": {"name": "horizon-ctl", "version": "fake"},
            "instructions": "fake"}}
    elif method == "tools/list":
        tools = [{"name": n, "description": "", "inputSchema": {"type": "object"}} for n in ALLOWED + FORBIDDEN]
        reply = {"jsonrpc": "2.0", "id": mid, "result": {"tools": tools}}
    elif method == "tools/call":
        name = params.get("name")
        args = params.get("arguments") or {}
        reply = {"jsonrpc": "2.0", "id": mid, "result": handle_call(name, args)}
    elif method == "ping":
        reply = {"jsonrpc": "2.0", "id": mid, "result": {}}
    else:
        reply = {"jsonrpc": "2.0", "id": mid, "error": {"code": -32601, "message": "Method not found"}}
    sys.stdout.write(json.dumps(reply) + "\n")
    sys.stdout.flush()
'''.replace("__ALLOWED__", repr(list(ALLOWED_TOOLS)))


class _McpTestClient:
    def __init__(self, ctl: Path, allow_macros: bool = True, extra_args: Optional[list[str]] = None,
                 env: Optional[dict[str, str]] = None):
        args = [sys.executable, str(Path(__file__).resolve()), "--ctl", str(ctl),
                "--socket", "fake.sock"]
        if allow_macros:
            args.append("--allow-macros")
        if extra_args:
            args.extend(extra_args)
        child_env = dict(os.environ)
        child_env["PYTHONIOENCODING"] = "utf-8"
        if env:
            child_env.update(env)
        self.proc = subprocess.Popen(
            args, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=None,
            text=True, encoding="utf-8", errors="replace", env=child_env,
        )
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._reader = threading.Thread(target=self._read, daemon=True)
        self._reader.start()
        self._next_id = 0

    def _read(self) -> None:
        try:
            assert self.proc.stdout is not None
            for line in self.proc.stdout:
                self._queue.put(line)
        except Exception:
            pass
        finally:
            self._queue.put(None)

    def rpc(self, method: str, params: Optional[dict] = None, timeout: float = 20.0) -> dict:
        self._next_id += 1
        rid = self._next_id
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "id": rid, "method": method,
                                          "params": params or {}}, ensure_ascii=False) + "\n")
        self.proc.stdin.flush()
        deadline = time.monotonic() + timeout
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise AssertionError(f"no reply to {method} within {timeout}s")
            try:
                line = self._queue.get(timeout=remaining)
            except queue.Empty:
                raise AssertionError(f"no reply to {method} within {timeout}s")
            if line is None:
                raise AssertionError(f"proxy exited while waiting for {method}")
            try:
                msg = json.loads(line)
            except ValueError:
                continue
            if isinstance(msg, dict) and msg.get("id") == rid:
                return msg

    def notify(self, method: str, params: Optional[dict] = None) -> None:
        assert self.proc.stdin is not None
        self.proc.stdin.write(json.dumps({"jsonrpc": "2.0", "method": method,
                                          "params": params or {}}) + "\n")
        self.proc.stdin.flush()

    def initialize(self) -> dict:
        reply = self.rpc("initialize", {"protocolVersion": "2025-06-18", "capabilities": {},
                                        "clientInfo": {"name": "self-test", "version": "1"}})
        self.notify("notifications/initialized")
        return reply

    def call_tool(self, name: str, arguments: Optional[dict] = None, timeout: float = 20.0) -> dict:
        return self.rpc("tools/call", {"name": name, "arguments": arguments or {}}, timeout=timeout)

    def close(self) -> int:
        if self.proc.poll() is None:
            try:
                if self.proc.stdin is not None:
                    self.proc.stdin.close()
            except Exception:
                pass
            try:
                self.proc.wait(timeout=5.0)
            except subprocess.TimeoutExpired:
                self.proc.kill()
                self.proc.wait(timeout=5.0)
        return self.proc.returncode


def _tool_summary(reply: dict) -> tuple[dict, bool]:
    assert "result" in reply, f"expected result, got {reply}"
    result = reply["result"]
    blocks = result.get("content") or []
    texts = [b.get("text", "") for b in blocks if isinstance(b, dict) and b.get("type") == "text"]
    assert texts, f"no text content: {reply}"
    return json.loads(texts[0]), bool(result.get("isError"))


class AgentMacrosTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile_dir())
        self.fake = self.tmp / "fake_horizon_ctl.py"
        self.fake.write_text(FAKE_HORIZON_CTL, encoding="utf-8")
        self.trace = self.tmp / "trace.jsonl"

    def _client(self, allow_macros: bool = True, extra_args: Optional[list[str]] = None,
                env: Optional[dict[str, str]] = None) -> _McpTestClient:
        full_env = {"FAKE_TRACE": str(self.trace)}
        if env:
            full_env.update(env)
        client = _McpTestClient(self.fake, allow_macros=allow_macros, extra_args=extra_args, env=full_env)
        self.addCleanup(client.close)
        return client

    def _trace_tools(self) -> list[str]:
        if not self.trace.is_file():
            return []
        return [json.loads(line)["tool"] for line in self.trace.read_text(encoding="utf-8").splitlines() if line.strip()]

    def _trace_entries(self) -> list[dict]:
        if not self.trace.is_file():
            return []
        return [json.loads(line) for line in self.trace.read_text(encoding="utf-8").splitlines() if line.strip()]

    def test_failed_target_gate_requires_a_new_target(self) -> None:
        gate = FailedTargetGate(ttl=30)
        args = {"x": 10, "y": 64, "z": 3}
        failed = {
            "result": {
                "isError": True,
                "content": [{"type": "text", "text": json.dumps({"error": "stuck", "kind": "state"})}],
            }
        }
        gate.after("goto", args, failed)
        blocked = gate.before("goto", args)
        self.assertIsNotNone(blocked)
        self.assertEqual(blocked["error"], "repeated_failed_target")
        gate.after("goto", args, {"result": {"isError": False, "content": []}})
        self.assertIsNone(gate.before("goto", args))

    def test_manual_and_macro_ignore_deep_logs(self):
        client = self._client(env={'FAKE_MODE': 'deep_only'})
        client.initialize()
        raw, err = _tool_summary(client.call_tool('find_block', {'block': 'minecraft:oak_log', 'radius': 60}))
        self.assertFalse(err)
        self.assertEqual((raw['nearest'], raw['count'], raw['filtered']), ([], 0, 1))
        for opts in ({}, {'log_type': 'oak_log'}, {'log_type': 'stone'}):
            self.assertTrue(_tool_summary(client.call_tool('macro_chop_tree', opts))[1])
        self.assertFalse(set(self._trace_tools()) & {'goto', 'break'})
        self.assertLessEqual(max(e['args']['radius'] for e in self._trace_entries() if e['tool'] == 'find_block'), 24)

    def test_macro_uses_valid_second_hit_and_clamps_path_timeout(self):
        client = self._client(env={'FAKE_MODE': 'mixed'})
        client.initialize()
        result, err = _tool_summary(client.call_tool('macro_chop_tree', {'count': 1}))
        self.assertFalse(err, result)
        self.assertEqual(result['items'], {'minecraft:oak_log': 1})
        paths = [e['args'] for e in self._trace_entries() if e['tool'] == 'goto']
        self.assertEqual(len(paths), 1)
        self.assertLessEqual(paths[0]['timeout'], 3)
        self.assertEqual(paths[0]['y'], 64)

    def test_guard_rejects_gap_including_macro_and_invalid_steps(self):
        client = self._client(env={'FAKE_MODE': 'gap'})
        client.initialize()
        for args in [dict(x=20,y=64,z=0), dict(x=6,y=64,z=0), dict(x=3,y=64,z=0,near=9)]:
            self.assertTrue(_tool_summary(client.call_tool('goto', args))[1], args)
        macro_reply = _tool_summary(client.call_tool('macro_chop_tree', {'count': 1}))
        self.assertTrue(macro_reply[1], macro_reply)
        self.assertNotIn('goto', self._trace_tools())
        self.assertNotIn('break', self._trace_tools())

    def test_station_blocks_manual_macro_and_table_in_kit(self):
        client = self._client(extra_args=['--agent', 'Agent10'], env={'FAKE_TABLE_NEAR':'1'})
        client.initialize()
        for tool, args in [('place', dict(x=1,y=64,z=1,item='minecraft:crafting_table')),
                           ('macro_craft', dict(item='crafting_table')),
                           ('chat', dict(text='!craft crafting_table 1'))]:
            result, err = _tool_summary(client.call_tool(tool, args))
            self.assertTrue(err, result)
            self.assertEqual(result['kind'], 'duplicate_station' if tool == 'place' else 'station_exists')
        self.assertFalse(set(self._trace_tools()) & {'place', 'chat'})
        self.assertFalse(_tool_summary(client.call_tool('macro_make_basic_tools'))[1])
        self.assertNotIn('!craft crafting_table 1', [e['args'].get('text') for e in self._trace_entries()])

    def test_station_owner_first_placement_chat_cooldown_and_no_implicit_table(self):
        client = self._client(extra_args=['--agent','Agent10'])
        client.initialize()
        self.assertTrue(_tool_summary(client.call_tool('macro_make_basic_tools'))[1])
        self.assertFalse(_tool_summary(client.call_tool('place', dict(x=2,y=64,z=1,item='crafting_table')))[1])
        self.assertTrue(_tool_summary(client.call_tool('place', dict(x=2,y=64,z=2,item='crafting_table')))[1])
        self.assertTrue(_tool_summary(client.call_tool('place', dict(x=1,y=64,z=0,item='furnace')))[1])
        self.assertEqual(self._trace_tools().count('place'), 1)
        for expected in (False, True):
            self.assertEqual(_tool_summary(client.call_tool('chat', dict(text='/teammsg report')))[1], expected)
        self.assertFalse(_tool_summary(client.call_tool('macro_craft', {'item':'stick'}))[1])
        self.assertEqual([e['args']['text'] for e in self._trace_entries() if e['tool']=='chat'],
                         ['/teammsg report', '!craft stick 1'])

    def test_stop_is_independent_of_stalled_mcp(self):
        client = self._client(extra_args=['--timeout','0.5'], env={'FAKE_MODE':'hang_goto'})
        client.initialize()
        reply = client.call_tool('goto', dict(x=2,y=64,z=0,timeout=90))
        self.assertEqual(reply['error']['data']['kind'], 'timeout')
        self.assertEqual(self._trace_tools().count('stop'), 1)
        result, err = _tool_summary(client.call_tool('goto', dict(x=3,y=64,z=0)))
        self.assertTrue(err)
        self.assertEqual(result['kind'], 'motion_cooldown')
        self.assertEqual(self._trace_tools().count('goto'), 1)

    def test_worksite_resumes_after_walk_and_finishes_on_real_loot(self):
        client = self._client(extra_args=['--agent','Agent11'], env={'FAKE_MODE':'dig','FAKE_HELD':'wooden_pickaxe'})
        client.initialize()
        def dig(x):
            return _tool_summary(client.call_tool('break', dict(x=x, y=63, z=1)))
        first, err = dig(0)
        self.assertFalse(err, first)
        self.assertEqual(first['worksite']['start'], [0,63,1])
        client.call_tool('goto', dict(x=2,y=64,z=0))
        refused, err = dig(3)
        self.assertTrue(err)
        self.assertEqual(refused['kind'], 'resume_site')
        self.assertEqual(dig(1)[0]['worksite']['stone'], 2)
        self.assertEqual(dig(2)[0]['checkpoint'], 'stone_ready')
        self.assertEqual(self._trace_tools().count('break'), 3)

    def test_table_in_hand_no_mining_or_implicit_place_or_reselection(self):
        client = self._client(extra_args=['--agent','Agent11'], env={'FAKE_HELD':'minecraft:crafting_table','FAKE_TABLE_NEAR':'1'})
        client.initialize()
        for name, args in [('select',dict(slot='1')), ('select',dict(slot='minecraft:crafting_table')),
                           ('place',dict(x=2,y=64,z=0)), ('break',dict(x=1,y=63,z=0))]:
            self.assertTrue(_tool_summary(client.call_tool(name, args))[1])
        self.assertFalse(set(self._trace_tools()) & {'place', 'break', 'select'})

    def test_interact_redirects_upper_door_to_lower_half(self) -> None:
        client = self._client(allow_macros=True, env={"FAKE_DOOR_HALF": "upper"})
        client.initialize()
        reply = client.call_tool("interact", {"x": 5, "y": 64, "z": 2})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        entries = self._trace_entries()
        blocks = [e for e in entries if e["tool"] == "block"]
        interacts = [e for e in entries if e["tool"] == "interact"]
        self.assertEqual(len(blocks), 1)
        self.assertGreaterEqual(len(interacts), 1)
        self.assertEqual(interacts[-1]["args"]["y"], 63)
        self.assertEqual(client.close(), 0)

        client = self._client(allow_macros=True, env={"FAKE_DOOR_HALF": "lower"})
        client.initialize()
        reply = client.call_tool("interact", {"x": 5, "y": 63, "z": 2})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        entries = self._trace_entries()
        interacts = [e for e in entries if e["tool"] == "interact"]
        self.assertEqual(interacts[-1]["args"]["y"], 63)
        self.assertEqual(client.close(), 0)

    def test_allowlist_matches_agent_loop(self) -> None:
        loop_path = Path(__file__).resolve().parent / "agent-loop.py"
        self.assertTrue(loop_path.is_file(), loop_path)
        tree = ast.parse(loop_path.read_text(encoding="utf-8"))
        found = None
        for node in tree.body:
            if isinstance(node, ast.Assign):
                for target in node.targets:
                    if isinstance(target, ast.Name) and target.id == "ALLOWED_TOOLS":
                        found = ast.literal_eval(node.value)
        self.assertIsNotNone(found, "ALLOWED_TOOLS not found in agent-loop.py")
        self.assertEqual(list(found), ALLOWED_TOOLS)
        for forbidden in ("quit", "launch", "give", "setblock", "camera", "screenshot", "world_delete", "connect"):
            self.assertNotIn(forbidden, ALLOWED_TOOLS)
        for macro in MACRO_TOOL_NAMES:
            self.assertNotIn(macro, ALLOWED_TOOLS)
            self.assertNotIn(macro, set(ALLOWED_TOOLS))

    def test_tools_list_filtering_and_flag(self) -> None:
        # Без --allow-macros: только allowlist, макросов нет.
        client = self._client(allow_macros=False)
        init = client.initialize()
        self.assertEqual(init["result"]["serverInfo"]["name"], "horizon-ctl")
        reply = client.rpc("tools/list", {})
        names = {t["name"] for t in reply["result"]["tools"]}
        self.assertEqual(names, set(ALLOWED_TOOLS))
        self.assertFalse(names & set(MACRO_TOOL_NAMES))
        self.assertEqual(client.close(), 0)

        # С --allow-macros: allowlist + ровно MACRO_TOOL_NAMES, остальное скрыто.
        client = self._client(allow_macros=True)
        client.initialize()
        reply = client.rpc("tools/list", {})
        names = {t["name"] for t in reply["result"]["tools"]}
        self.assertEqual(names, set(ALLOWED_TOOLS) | set(MACRO_TOOL_NAMES))
        for forbidden in ("quit", "launch", "give", "setblock", "camera", "screenshot", "world_delete"):
            self.assertNotIn(forbidden, names)
        self.assertEqual(client.close(), 0)

    def test_allowed_call_and_forbidden_rejection(self) -> None:
        client = self._client(allow_macros=True)
        client.initialize()
        reply = client.call_tool("state")
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error)
        self.assertEqual(summary["player"]["block_pos"], [0, 64, 0])
        # Запрещённые инструменты не пересылаются дочернему серверу.
        for forbidden in ("quit", "launch", "give", "setblock"):
            bad = client.call_tool(forbidden)
            self.assertIn("error", bad)
            self.assertEqual(bad["error"]["code"], -32602)
            self.assertIn(forbidden, bad["error"]["message"])
        # Макрос без флага тоже неизвестен.
        self.assertNotIn("quit", self._trace_tools())
        self.assertEqual(client.close(), 0)

        client = self._client(allow_macros=False)
        client.initialize()
        bad = client.call_tool("macro_chop_tree")
        self.assertIn("error", bad)
        self.assertEqual(bad["error"]["code"], -32602)
        self.assertEqual(client.close(), 0)

    def test_proxy_forwards_notification_ping_and_unknown_method(self) -> None:
        client = self._client(allow_macros=True)
        client.initialize()
        ping = client.rpc("ping", {})
        self.assertEqual(ping.get("result"), {})
        unknown = client.rpc("no/such/method", {})
        self.assertEqual(unknown["error"]["code"], -32601)
        self.assertEqual(client.close(), 0)

    def test_manual_far_goto_auto_travels_in_checked_segments(self) -> None:
        client = self._client(allow_macros=True, env={'FAKE_GOTO_MOVE': '1'})
        client.initialize()
        reply = client.call_tool('goto', {'x': 25, 'y': 64, 'z': 5, 'near': 2.0, 'timeout': 3})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary.get('ok'), summary)
        self.assertGreaterEqual(self._trace_tools().count('goto'), 2)
        self.assertEqual(client.close(), 0)

    def test_manual_far_goto_with_resource_height_snaps_to_surface_and_walks(self) -> None:
        client = self._client(allow_macros=True, env={'FAKE_GOTO_MOVE': '1'})
        client.initialize()
        summary, is_error = _tool_summary(client.call_tool('goto', {'x': 25, 'y': 90, 'z': 0, 'timeout': 3}))
        self.assertFalse(is_error, summary)
        self.assertTrue(summary.get('ok'), summary)
        self.assertEqual(summary.get('position', [None, None])[1], 64.0)
        self.assertGreaterEqual(self._trace_tools().count('goto'), 2)
        self.assertEqual(client.close(), 0)

    def test_manual_goto_to_occupied_block_steps_to_standable_neighbor(self) -> None:
        client = self._client(allow_macros=True,
                              env={'FAKE_GOTO_MOVE': '1', 'FAKE_MODE': 'target_block'})
        client.initialize()
        reply = client.call_tool('goto', {'x': 5, 'y': 64, 'z': 0, 'near': 0.6, 'timeout': 3})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary.get('ok'), summary)
        self.assertNotEqual(summary.get('position', [5])[0], 5)
        self.assertEqual(self._trace_tools().count('goto'), 1)
        self.assertEqual(client.close(), 0)

    def test_macro_travel_walks_multiple_checked_steps_and_reports_progress(self) -> None:
        client = self._client(allow_macros=True, env={'FAKE_GOTO_MOVE': '1'})
        client.initialize()
        reply = client.call_tool('macro_travel', {'x': 25, 'y': 64, 'z': 5, 'near': 1.5, 'max_steps': 5})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary['ok'], summary)
        self.assertTrue(summary['arrived'])
        self.assertEqual(summary['stopped_reason'], 'arrived')
        self.assertEqual(summary['steps'], 3)
        self.assertLess(summary['distance_remaining'], summary['distance_before'])
        tools = self._trace_tools()
        self.assertGreaterEqual(tools.count('goto'), 3)
        self.assertEqual(client.close(), 0)

    def test_macro_travel_stops_on_max_steps_or_bad_target(self) -> None:
        client = self._client(allow_macros=True, env={'FAKE_GOTO_MOVE': '1'})
        client.initialize()
        summary, is_error = _tool_summary(client.call_tool('macro_travel', {
            'x': 25, 'y': 64, 'z': 5, 'max_steps': 1}))
        self.assertTrue(is_error)
        self.assertFalse(summary['ok'])
        self.assertEqual(summary['steps'], 1)
        self.assertEqual(summary['stopped_reason'], 'max_steps')
        self.assertFalse(summary['arrived'])
        bad, is_error = _tool_summary(client.call_tool('macro_travel', {'x': 'bad', 'y': 64, 'z': 5}))
        self.assertTrue(is_error)
        self.assertEqual(bad['stopped_reason'], 'invalid_arguments')
        self.assertEqual(client.close(), 0)

    def test_read_observation_gate_refuses_repeat_and_action_resets(self) -> None:
        client = self._client(allow_macros=True)
        client.initialize()
        for _ in range(2):
            summary, err = _tool_summary(client.call_tool('block', {'x': 0, 'y': 64, 'z': 0}))
            self.assertFalse(err, summary)
        blocked, err = _tool_summary(client.call_tool('block', {'x': 0, 'y': 64, 'z': 0}))
        self.assertTrue(err, blocked)
        self.assertEqual(blocked['kind'], 'too_many_observations')
        moved, err = _tool_summary(client.call_tool('goto', {'x': 1, 'y': 64, 'z': 0}))
        self.assertFalse(err, moved)
        after, err = _tool_summary(client.call_tool('block', {'x': 0, 'y': 64, 'z': 0}))
        self.assertFalse(err, after)
        self.assertEqual(client.close(), 0)

    def test_team_site_allows_one_dig_claim_and_refuses_new_pit(self) -> None:
        coord = self.tmp / 'team-worksites.json'
        env = {'FAKE_GOTO_MOVE': '1', 'FAKE_HELD': 'minecraft:wooden_pickaxe'}
        first = self._client(allow_macros=True, extra_args=['--coord-file', str(coord), '--agent', 'Agent09'], env=env)
        first.initialize()
        mine, err = _tool_summary(first.call_tool('break', {'x': 1, 'y': 63, 'z': 0, 'timeout': 3}))
        self.assertFalse(err, mine)
        self.assertEqual(first.close(), 0)
        claim = json.loads(coord.read_text(encoding='utf-8'))
        self.assertEqual(claim['wolves']['agent'], 'Agent09')
        second = self._client(allow_macros=True, extra_args=['--coord-file', str(coord), '--agent', 'Agent10'], env=env)
        second.initialize()
        blocked, err = _tool_summary(second.call_tool('break', {'x': 5, 'y': 63, 'z': 0, 'timeout': 3}))
        self.assertTrue(err, blocked)
        self.assertEqual(blocked['kind'], 'team_site')
        allowed, err = _tool_summary(second.call_tool('break', {'x': 2, 'y': 62, 'z': 0, 'timeout': 3}))
        self.assertFalse(err, allowed)
        self.assertEqual(second.close(), 0)

    def test_macro_dig_stairs_descends_continuously_until_cobble_ready(self) -> None:
        client = self._client(allow_macros=True,
                              env={'FAKE_GOTO_MOVE': '1', 'FAKE_HELD': 'minecraft:wooden_pickaxe'})
        client.initialize()
        summary, is_error = _tool_summary(client.call_tool('macro_dig_stairs', {
            'cobble': 3, 'max_steps': 5, 'direction': 'east'}))
        self.assertFalse(is_error, summary)
        self.assertTrue(summary['ok'], summary)
        self.assertEqual(summary['stopped_reason'], 'cobble_ready')
        self.assertEqual(summary['steps'], 2)
        self.assertEqual(summary['blocks'], 3)
        self.assertEqual(summary['cobblestone_gained'], 3)
        self.assertEqual(client.close(), 0)

    def test_macro_dig_stairs_requires_pickaxe_and_returns_partial_at_limit(self) -> None:
        client = self._client(allow_macros=True, env={'FAKE_GOTO_MOVE': '1'})
        client.initialize()
        bad, is_error = _tool_summary(client.call_tool('macro_dig_stairs', {'direction': 'east'}))
        self.assertTrue(is_error)
        self.assertEqual(bad['stopped_reason'], 'need_pickaxe')
        self.assertEqual(bad['steps'], 0)
        self.assertEqual(client.close(), 0)

        client = self._client(allow_macros=True,
                              env={'FAKE_GOTO_MOVE': '1', 'FAKE_HELD': 'minecraft:wooden_pickaxe'})
        client.initialize()
        part, is_error = _tool_summary(client.call_tool('macro_dig_stairs', {
            'cobble': 8, 'max_steps': 1, 'direction': 'east'}))
        self.assertFalse(is_error, part)
        self.assertTrue(part['ok'])
        self.assertEqual(part['stopped_reason'], 'max_steps')
        self.assertEqual(part['steps'], 1)
        self.assertEqual(client.close(), 0)

    def test_macro_chop_far_tree_approaches_without_model_goto_loop(self) -> None:
        client = self._client(allow_macros=True, env={'FAKE_GOTO_MOVE': '1', 'FAKE_LOG_X': '22',
                                                       'FAKE_LOGS': '1'})
        client.initialize()
        summary, is_error = _tool_summary(client.call_tool('macro_chop_tree', {'count': 1}))
        self.assertFalse(is_error, summary)
        self.assertTrue(summary['ok'])
        self.assertEqual(summary['logs_collected'], 1)
        self.assertTrue(summary['approach']['arrived'])
        self.assertGreater(summary['approach']['steps'], 1)
        self.assertEqual(summary['items'].get('minecraft:oak_log'), 1)
        self.assertEqual(client.close(), 0)

    def test_macro_chop_tree_success_with_explicit_log_type(self) -> None:
        client = self._client(allow_macros=True)
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 3, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["logs_collected"], 3)
        self.assertEqual(summary["items"].get("minecraft:oak_log"), 3)
        self.assertEqual(summary["stopped_reason"], "count_reached")
        self.assertGreater(summary["tool_calls"], 0)
        self.assertIn("duration_s", summary)
        tools = self._trace_tools()
        self.assertTrue(set(tools) <= set(ALLOWED_TOOLS), set(tools) - set(ALLOWED_TOOLS))
        self.assertIn("find_block", tools)
        self.assertIn("goto", tools)
        self.assertIn("look_at", tools)
        self.assertIn("break", tools)
        self.assertIn("collect", tools)
        self.assertEqual(tools.count("break"), 3)
        self.assertEqual(client.close(), 0)

    def test_macro_chop_tree_autodetects_log_type(self) -> None:
        client = self._client(allow_macros=True)
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertEqual(summary["log_type"], "oak_log")
        self.assertEqual(summary["logs_collected"], 1)
        self.assertEqual(client.close(), 0)

    def test_macro_chop_tree_no_logs(self) -> None:
        client = self._client(allow_macros=True, env={"FAKE_LOGS": "0"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 2, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["logs_collected"], 0)
        self.assertEqual(summary["stopped_reason"], "no_more_logs")
        self.assertEqual(client.close(), 0)

    def test_macro_craft_success_error_and_banned(self) -> None:
        client = self._client(allow_macros=True)
        client.initialize()
        reply = client.call_tool("macro_craft", {"item": "stick", "count": 2})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["crafted"], 8)
        self.assertIn("[craft] crafted 8x stick", summary["reply"])

        reply = client.call_tool("macro_craft", {"item": "diamond_pickaxe"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertIn("not enough ingredients", summary["error"])

        reply = client.call_tool("macro_craft", {"item": "tnt"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertIn("banned", summary["error"])
        chats = [e["args"].get("text", "") for e in self._trace_entries() if e["tool"] == "chat"]
        self.assertIn("!craft stick 2", chats)
        self.assertFalse(any("tnt" in c for c in chats))
        self.assertEqual(client.close(), 0)

    def test_macro_make_basic_tools(self) -> None:
        client = self._client(allow_macros=True,
                              env={"FAKE_INV": json.dumps({"minecraft:crafting_table": 1}),
                                   "FAKE_TABLE_NEAR": "1"})
        client.initialize()
        reply = client.call_tool("macro_make_basic_tools", {})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary["ok"])
        self.assertEqual([r["item"] for r in summary["results"]],
                         ["crafting_table", "wooden_pickaxe", "wooden_axe", "wooden_sword"])
        self.assertEqual(summary["results"][0]["status"], "already_have")
        self.assertTrue(all(r["status"] == "crafted" for r in summary["results"][1:]))
        chats = [e["args"].get("text", "") for e in self._trace_entries() if e["tool"] == "chat"]
        self.assertEqual(chats, ["!craft wooden_pickaxe 1", "!craft wooden_axe 1",
                                 "!craft wooden_sword 1"])
        self.assertEqual(client.close(), 0)

    def test_macro_make_basic_tools_skips_owned_and_stops_on_failure(self) -> None:
        client = self._client(allow_macros=True,
                              env={"FAKE_INV": json.dumps({"minecraft:crafting_table": 1}),
                                   "FAKE_MODE": "no_craft_reply", "FAKE_TABLE_NEAR": "1"})
        client.initialize()
        # crafting_table уже есть -> пропускаем; wooden_pickaxe не получает ответ -> failed, остальные skipped.
        reply = client.call_tool("macro_make_basic_tools", {}, timeout=15)
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["results"][0]["status"], "already_have")
        self.assertEqual(summary["results"][1]["status"], "failed")
        self.assertEqual(summary["results"][2]["status"], "skipped")
        self.assertEqual(summary["results"][3]["status"], "skipped")
        chats = [e["args"].get("text", "") for e in self._trace_entries() if e["tool"] == "chat"]
        self.assertEqual(chats, ["!craft wooden_pickaxe 1"])
        self.assertEqual(client.close(), 0)

    def test_macro_chop_tree_timeout_and_proxy_recovers(self) -> None:
        client = self._client(allow_macros=True,
                              extra_args=["--macro-budget", "1.2"],
                              env={"FAKE_MODE": "hang_break"})
        client.initialize()
        started = time.monotonic()
        reply = client.call_tool("macro_chop_tree", {"count": 2, "log_type": "oak_log"}, timeout=10)
        elapsed = time.monotonic() - started
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["logs_collected"], 0)
        self.assertLess(elapsed, 1.0 + 1.5, f"macro exceeded budget: {elapsed:.2f}s")
        self.assertIn(summary["stopped_reason"], ("time_budget", "all_attempts_failed"))
        self.assertTrue(summary.get("errors") or summary.get("error"))
        # Опоздавший ответ break отброшен; прокси жив и обслуживает следующий вызов.
        state = client.call_tool("state", timeout=10)
        state_summary, state_error = _tool_summary(state)
        self.assertFalse(state_error)
        self.assertEqual(state_summary["screen"], "playing")
        self.assertEqual(client.close(), 0)

    def test_macro_craft_no_reply_timeout(self) -> None:
        client = self._client(allow_macros=True,
                              extra_args=["--craft-wait", "0.4"],
                              env={"FAKE_MODE": "no_craft_reply"})
        client.initialize()
        started = time.monotonic()
        reply = client.call_tool("macro_craft", {"item": "stick"}, timeout=10)
        elapsed = time.monotonic() - started
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertIn("no [craft] reply", summary["error"])
        self.assertLess(elapsed, 4.0)
        self.assertEqual(client.close(), 0)

    def test_trace_file_forwarded_tool_fields_and_no_args(self) -> None:
        trace_path = self.tmp / "nested" / "dir" / "Agent01-tools.jsonl"
        client = self._client(allow_macros=True,
                              extra_args=["--trace-file", str(trace_path), "--agent", "Agent01"])
        client.initialize()
        before_ms = int(time.time() * 1000)
        reply = client.call_tool("state")
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error)
        self.assertEqual(summary["screen"], "playing")
        # Запрещённый инструмент не должен попадать в трассу (и не пересылается).
        bad = client.call_tool("quit")
        self.assertIn("error", bad)
        self.assertEqual(client.close(), 0)
        after_ms = int(time.time() * 1000)
        self.assertTrue(trace_path.is_file(), "trace file was not created with parent dirs")
        raw = trace_path.read_text(encoding="utf-8")
        lines = [line for line in raw.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, raw)
        entry = json.loads(lines[0])
        self.assertEqual(set(entry), {"ts", "tool", "ms", "ok", "agent"})
        self.assertEqual(entry["tool"], "state")
        self.assertIs(entry["ok"], True)
        self.assertEqual(entry["agent"], "Agent01")
        self.assertIsInstance(entry["ts"], int)
        self.assertGreaterEqual(entry["ts"], before_ms - 1000)
        self.assertLessEqual(entry["ts"], after_ms + 1000)
        self.assertIsInstance(entry["ms"], (int, float))
        self.assertGreaterEqual(entry["ms"], 0.0)
        self.assertLess(entry["ms"], 10_000.0)
        # Ни аргументов, ни ответа инструмента в трассе нет.
        for forbidden_text in ("player", "block_pos", "screen", "arguments"):
            self.assertNotIn(forbidden_text, raw)

    def test_trace_file_macro_steps_and_failure_ok_flag(self) -> None:
        trace_path = self.tmp / "macro-tools.jsonl"
        client = self._client(allow_macros=True,
                              extra_args=["--trace-file", str(trace_path), "--agent", "Agent02"])
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 2, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        reply = client.call_tool("macro_craft", {"item": "stick", "count": 1})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertEqual(client.close(), 0)
        raw = trace_path.read_text(encoding="utf-8")
        entries = [json.loads(line) for line in raw.splitlines() if line.strip()]
        self.assertTrue(entries)
        for entry in entries:
            self.assertEqual(set(entry), {"ts", "tool", "ms", "ok", "agent"})
            self.assertEqual(entry["agent"], "Agent02")
            self.assertGreaterEqual(entry["ms"], 0.0)
            self.assertLess(entry["ms"], 10_000.0)
        tools = [entry["tool"] for entry in entries]
        for expected in ("state", "inventory", "find_block", "goto", "look_at", "break",
                         "collect", "chat", "events"):
            self.assertIn(expected, tools)
        self.assertEqual(tools.count("break"), 2)
        self.assertTrue(all(entry["ok"] for entry in entries))
        # Аргументы макросов и содержимое ответов не логируются.
        for forbidden_text in ("oak_log", "!craft", "stick", "player", "block_pos", "arguments"):
            self.assertNotIn(forbidden_text, raw)

        # Ошибочный/таймаутный downstream-вызов пишется с ok=false.
        bad_trace = self.tmp / "timeout-tools.jsonl"
        client = self._client(allow_macros=True,
                              extra_args=["--macro-budget", "1.2", "--trace-file", str(bad_trace),
                                          "--agent", "Agent03"],
                              env={"FAKE_MODE": "hang_break"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 2, "log_type": "oak_log"}, timeout=10)
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        state = client.call_tool("state", timeout=10)
        self.assertFalse(_tool_summary(state)[1])
        self.assertEqual(client.close(), 0)
        entries = [json.loads(line) for line in bad_trace.read_text(encoding="utf-8").splitlines() if line.strip()]
        breaks = [entry for entry in entries if entry["tool"] == "break"]
        self.assertTrue(breaks, entries)
        self.assertTrue(any(entry["ok"] is False for entry in breaks), breaks)
        self.assertTrue(any(entry["ms"] >= 300.0 for entry in breaks), breaks)

    def test_trace_file_unwritable_warns_without_failing(self) -> None:
        blocker = self.tmp / "not-a-directory"
        blocker.write_text("x", encoding="utf-8")
        bad_trace = blocker / "trace.jsonl"  # родитель — файл, создать каталог нельзя
        env = dict(os.environ)
        env.update({"PYTHONIOENCODING": "utf-8", "FAKE_TRACE": str(self.trace),
                    "AW_TRACE_FILE": str(bad_trace), "AW_AGENT": "Agent04"})
        payload = json.dumps({"macro": "macro_craft", "arguments": {"item": "stick", "count": 1}})
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--ctl", str(self.fake),
             "--socket", "fake.sock", "--json", payload],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        summary = json.loads(proc.stdout)  # stdout остаётся чистым JSON даже с warning
        self.assertTrue(summary["ok"])
        self.assertIn("trace file", proc.stderr.lower())

    def test_macro_radius_rejects_far_logs_and_normal_works(self) -> None:
        # Лог на x=10 (~10.05 блока от игрока 0.5,64,0.5): при --macro-radius 8 отвергается.
        client = self._client(allow_macros=True, extra_args=["--macro-radius", "8"])
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["logs_collected"], 0)
        self.assertEqual(summary["stopped_reason"], "no_logs_within_radius")
        self.assertIn("macro radius", summary["error"])
        self.assertGreaterEqual(summary["rejected_out_of_radius"], 1)
        self.assertEqual(client.close(), 0)
        entries = self._trace_entries()
        tools = [e["tool"] for e in entries]
        self.assertNotIn("goto", tools)
        self.assertNotIn("break", tools)
        find_calls = [e for e in entries if e["tool"] == "find_block"]
        self.assertTrue(find_calls)
        self.assertTrue(all(e["args"]["radius"] <= 8 for e in find_calls), find_calls)
        ent_calls = [e for e in entries if e["tool"] == "entities"]
        self.assertTrue(ent_calls)
        self.assertTrue(all(e["args"]["radius"] <= 8 for e in ent_calls), ent_calls)

        # Тот же лог в радиусе 16 проходит штатно; find_block/entities ограничены.
        self.trace = self.tmp / "trace-radius-ok.jsonl"
        client = self._client(allow_macros=True, extra_args=["--macro-radius", "16"])
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["logs_collected"], 1)
        self.assertEqual(summary["rejected_out_of_radius"], 0)
        self.assertEqual(client.close(), 0)
        entries = self._trace_entries()
        find_calls = [e for e in entries if e["tool"] == "find_block"]
        self.assertTrue(find_calls and all(e["args"]["radius"] <= 16 for e in find_calls), find_calls)

    def test_macro_time_budget_returns_clear_error_json(self) -> None:
        client = self._client(allow_macros=True,
                              extra_args=["--macro-budget", "0.5"],
                              env={"FAKE_MODE": "hang_break", "FAKE_HANG_S": "1.2"})
        client.initialize()
        started = time.monotonic()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"}, timeout=10)
        elapsed = time.monotonic() - started
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["logs_collected"], 0)
        self.assertEqual(summary["stopped_reason"], "time_budget")
        self.assertIn("budget", summary["error"])
        self.assertIn("duration_s", summary)
        self.assertLess(elapsed, 1.5)
        self.assertEqual(client.close(), 0)

    def test_macro_danger_low_health_dead_and_threshold_override(self) -> None:
        # health 5 < default --danger-health 8 -> abort до любых goto/break/chat.
        client = self._client(allow_macros=True, env={"FAKE_HEALTH": "5"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["aborted"], "danger")
        self.assertEqual(summary["danger"]["reason"], "low_health")
        self.assertEqual(summary["danger"]["health"], 5.0)
        self.assertEqual(summary["danger"]["threshold"], 8.0)
        self.assertIn("danger", summary["error"])
        tools = [e["tool"] for e in self._trace_entries()]
        self.assertNotIn("goto", tools)
        self.assertNotIn("break", tools)
        # macro_craft тоже абортится до chat.
        reply = client.call_tool("macro_craft", {"item": "stick"})
        summary_craft, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertEqual(summary_craft["aborted"], "danger")
        self.assertNotIn("chat", [e["tool"] for e in self._trace_entries()])
        self.assertEqual(client.close(), 0)

        # --danger-health 4: health 5 выше порога -> штатная работа.
        self.trace = self.tmp / "trace-threshold.jsonl"
        client = self._client(allow_macros=True, extra_args=["--danger-health", "4"],
                              env={"FAKE_HEALTH": "5"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertEqual(summary["logs_collected"], 1)
        self.assertEqual(client.close(), 0)

        # screen=dead -> aborted danger, reason dead.
        self.trace = self.tmp / "trace-dead.jsonl"
        client = self._client(allow_macros=True, env={"FAKE_DEAD": "1"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertEqual(summary["aborted"], "danger")
        self.assertEqual(summary["danger"]["reason"], "dead")
        self.assertEqual(client.close(), 0)

    def test_macro_danger_hostile_entity_abort_and_far_hostile_ok(self) -> None:
        client = self._client(allow_macros=True, env={"FAKE_HOSTILE": "minecraft:zombie"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertEqual(summary["aborted"], "danger")
        self.assertEqual(summary["danger"]["reason"], "hostile")
        self.assertEqual(summary["danger"]["count"], 1)
        self.assertEqual(summary["danger"]["hostiles"][0]["type"], "minecraft:zombie")
        self.assertIn("hostile", summary["error"])
        tools = [e["tool"] for e in self._trace_entries()]
        self.assertNotIn("goto", tools)
        self.assertNotIn("break", tools)
        reply = client.call_tool("macro_craft", {"item": "stick"})
        summary_craft, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertEqual(summary_craft["aborted"], "danger")
        self.assertNotIn("chat", [e["tool"] for e in self._trace_entries()])
        self.assertEqual(client.close(), 0)

        # Враг дальше --danger-radius (12 > 8) игнорируется -> обычный путь.
        self.trace = self.tmp / "trace-far-hostile.jsonl"
        client = self._client(allow_macros=True,
                              env={"FAKE_HOSTILE": "minecraft:zombie", "FAKE_HOSTILE_DISTANCE": "12"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 1, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertEqual(summary["logs_collected"], 1)
        self.assertEqual(client.close(), 0)

    def test_macro_danger_between_steps_aborts_with_partial_progress(self) -> None:
        # После первого break появляется зомби; второй шаг (goto) не начинается.
        client = self._client(allow_macros=True, env={"FAKE_HOSTILE_AFTER_BREAK": "1"})
        client.initialize()
        reply = client.call_tool("macro_chop_tree", {"count": 2, "log_type": "oak_log"})
        summary, is_error = _tool_summary(reply)
        self.assertTrue(is_error)
        self.assertFalse(summary["ok"])
        self.assertEqual(summary["aborted"], "danger")
        self.assertEqual(summary["danger"]["reason"], "hostile")
        self.assertEqual(summary["logs_collected"], 1)
        self.assertGreaterEqual(summary["attempts"], 1)
        tools = [e["tool"] for e in self._trace_entries()]
        self.assertEqual(tools.count("break"), 1)
        after_break = tools[tools.index("break") + 1:]
        self.assertNotIn("goto", after_break)
        self.assertNotIn("look_at", after_break)
        self.assertEqual(client.close(), 0)

    def test_standalone_json_mode(self) -> None:
        env = dict(os.environ)
        env.update({"PYTHONIOENCODING": "utf-8", "FAKE_TRACE": str(self.trace)})
        payload = json.dumps({"macro": "macro_craft", "arguments": {"item": "stick", "count": 1}})
        proc = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--ctl", str(self.fake),
             "--socket", "fake.sock", "--json", payload],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=20,
        )
        self.assertEqual(proc.returncode, 0, proc.stderr + proc.stdout)
        summary = json.loads(proc.stdout)
        self.assertTrue(summary["ok"])
        self.assertEqual(summary["crafted"], 4)

        bad = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--ctl", str(self.fake),
             "--socket", "fake.sock", "--json", json.dumps({"macro": "macro_nope"})],
            capture_output=True, text=True, encoding="utf-8", env=env, timeout=20,
        )
        self.assertEqual(bad.returncode, 2)
        self.assertFalse(json.loads(bad.stdout)["ok"])


def tempfile_dir() -> str:
    import tempfile
    tmp = tempfile.TemporaryDirectory(prefix="agent-macros-test-")
    _KEEP_TEMP.append(tmp)
    return tmp.name


_KEEP_TEMP: list[Any] = []


def _run_self_tests() -> int:
    suite = unittest.TestLoader().loadTestsFromTestCase(AgentMacrosTests)
    result = unittest.TextTestRunner(verbosity=2).run(suite)
    return 0 if result.wasSuccessful() else 1


if __name__ == "__main__":
    if "--self-test" in sys.argv[1:]:
        raise SystemExit(_run_self_tests())
    raise SystemExit(main())

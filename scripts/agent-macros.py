#!/usr/bin/env python3
"""MCP-прокси с безопасными макросами для агентов Horizon.

Схема:
    pi --stdio--> scripts/agent-macros.py --stdio--> horizon-ctl --socket <sock> mcp

Прокси:
- запускает дочерний `horizon-ctl --socket <sock> mcp` (никакого shell, только argv);
- пропускает `initialize`/`tools/list`/`tools/call` и прочие JSON-RPC методы;
- в `tools/list` оставляет только инструменты из ALLOWED_TOOLS (как в agent-loop.py);
- с `--allow-macros` добавляет макросы `macro_chop_tree`, `macro_craft`,
  `macro_make_basic_tools`, которые сами вызывают только разрешённые инструменты того же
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

# Точная копия ALLOWED_TOOLS из scripts/agent-loop.py (тест проверяет равенство).
ALLOWED_TOOLS = [
    "state", "inventory", "entities", "find_block", "block", "looking_at",
    "messages", "events", "goto", "look_at", "break", "place", "interact",
    "use_item", "select", "attack", "hunt", "collect", "drop", "respawn",
    "stop", "chat", "wait", "wait_for", "close",
]

MACRO_TOOL_NAMES = ("macro_chop_tree", "macro_craft", "macro_make_basic_tools")

DEFAULT_CTL = Path(__file__).resolve().parent.parent / "tmp/horizon-bin/client/horizon-ctl"
DEFAULT_TIMEOUT_S = 90.0
DEFAULT_MACRO_BUDGET_S = 75.0
DEFAULT_CRAFT_WAIT_S = 6.0
DEFAULT_MACRO_RADIUS = 24.0
DEFAULT_DANGER_HEALTH = 8.0
DEFAULT_DANGER_RADIUS = 8.0
FAILED_TARGET_TTL_S = 90.0
FAILED_TARGET_RETRY_S = 8.0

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

MAX_CHOP_COUNT = 16
MAX_CRAFT_COUNT = 64
BANNED_CRAFT_ITEMS = {"tnt", "end_crystal", "tnt_minecart"}
ITEM_RE = re.compile(r"^(?:minecraft:)?[a-z0-9_]+$")
# Доступные в оверворлде виды брёвен; первый найденный минимум по distance побеждает.
LOG_CANDIDATES = (
    "oak_log", "birch_log", "spruce_log", "jungle_log", "acacia_log",
    "dark_oak_log", "mangrove_log", "cherry_log", "pale_oak_log",
)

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
        "Chop up to count logs in one call: find nearest log (optional log_type; otherwise "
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
        "Craft the basic wooden kit in order through `!craft`: crafting_table (skipped if "
        "already carried), wooden_pickaxe, then wooden_axe/wooden_sword unless disabled. "
        "Danger is re-checked before each step. 3x3 tools still need a crafting table PLACED "
        "within 4 blocks (this macro does not place it). Returns concise JSON {ok, results, error?}.",
        {
            "include_axe": {"type": "boolean", "default": True, "description": "also craft wooden_axe"},
            "include_sword": {"type": "boolean", "default": True, "description": "also craft wooden_sword"},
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
        if all(isinstance(value, (int, float)) and not isinstance(value, bool) for value in values):
            return name, *(round(float(value), 3) for value in values)
    if name in {"hunt", "attack"}:
        value = arguments.get("id")
        if isinstance(value, (int, float)) and not isinstance(value, bool):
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
                 trace_file: Optional[str] = None, agent: Optional[str] = None):
        self.ctl = str(ctl)
        self.sock = str(sock)
        self.timeout = float(timeout)
        self._lock = threading.Lock()
        self._queue: "queue.Queue[Optional[str]]" = queue.Queue()
        self._next_id = 1_000_000
        self._closed = False
        argv = [self.ctl, "--socket", self.sock, "mcp"]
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

    def call_tool(self, name: str, arguments: dict, timeout: float) -> ToolResult:
        msg = {
            "jsonrpc": "2.0",
            "method": "tools/call",
            "params": {"name": name, "arguments": arguments or {}},
        }
        started = time.perf_counter()
        try:
            reply = self.request(msg, timeout=timeout)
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

    def forward_tool_call(self, msg: dict, name: str, timeout: float) -> dict:
        """Переслать разрешённый tools/call и записать тайминг в трассу."""
        started = time.perf_counter()
        try:
            reply = self.request(msg, timeout=timeout)
        except Exception:
            self._trace(name, started, False)
            raise
        reply["id"] = msg.get("id")
        result = reply.get("result")
        ok = "error" not in reply and isinstance(result, dict) and not bool(result.get("isError"))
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
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _vec3(value: Any) -> Optional[tuple[float, float, float]]:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        if all(_valid_number(v) for v in value):
            return float(value[0]), float(value[1]), float(value[2])
    return None


def _parse_state_data(data: Any) -> dict:
    """Мягкий разбор ответа state (форма Horizon: screen, player.health/position)."""
    out: dict[str, Any] = {"dead": False, "health": None, "position": None,
                           "screen": None, "player_present": False}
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
        if player.get("dead") is True or player.get("is_dead") is True:
            dead = True
        position = _vec3(player.get("position")) or _vec3(player.get("block_pos"))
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
    return base in HOSTILE_TYPES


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

    # --- инфраструктура ---
    def _call(self, tool: str, arguments: dict, cap: float) -> ToolResult:
        remaining = _now_remaining(self.deadline)
        if remaining <= 0.25:
            raise MacroBudgetExceeded(f"macro time budget {self.budget:g}s exhausted before {tool}")
        self.tool_calls += 1
        timeout = max(0.2, min(float(cap), remaining))
        return self.downstream.call_tool(tool, arguments, timeout=timeout)

    def run(self, name: str, arguments: dict) -> dict:
        started = time.monotonic()
        self.tool_calls = 0
        self.deadline = started + self.budget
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
        if health is not None and health < self.danger_health:
            details = {"reason": "low_health", "health": health, "threshold": self.danger_health}
            raise DangerAbort(f"health {health:g} < {self.danger_health:g} (threshold)", details)
        if self.danger_radius <= 0:
            return
        ent = self._call("entities", {"radius": self.danger_radius}, cap=8)
        if not ent.ok:
            return  # нет данных о сущностях — не выдумываем опасность (fail-open)
        entities = _extract_entities(ent.data)
        if entities is None:
            return  # неизвестная форма ответа entities — пропускаем проверку сущностей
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
        fb = self._call("find_block", {"block": "crafting_table", "radius": 4}, cap=8)
        if not fb.ok:
            return None, fb.error or "find_block failed"
        data = fb.data if isinstance(fb.data, dict) else {}
        nearest = data.get("nearest")
        if not isinstance(nearest, list):
            return None, "find_block returned an unknown response"
        return bool(nearest), ""

    # --- macro_chop_tree ---
    def _resolve_log_type(self, log_type: Optional[str], radius: int, errors: list[str]) -> Optional[str]:
        if log_type:
            return log_type
        best: Optional[tuple[float, str]] = None
        for candidate in LOG_CANDIDATES:
            fb = self._call("find_block", {"block": candidate, "radius": radius}, cap=20)
            if not fb.ok:
                errors.append(f"find_block {candidate}: {fb.error}")
                continue
            data = fb.data if isinstance(fb.data, dict) else {}
            nearest = data.get("nearest")
            if not isinstance(nearest, list) or not nearest:
                continue
            first = nearest[0]
            if not isinstance(first, dict):
                continue
            pos = _pos3(first.get("pos"))
            dist = first.get("distance")
            if pos is not None and _valid_number(dist):
                if best is None or float(dist) < best[0]:
                    best = (float(dist), candidate)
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
            if self._known_pos is None:
                warnings.append("player position unknown: radius filter relies on find_block radius")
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
                    summary["error"] = "no logs found nearby"
                    return summary

            attempted: set[tuple[int, int, int]] = set()
            failures = 0
            max_attempts = count + 6
            logs = 0
            stop_reason = "count_reached"
            try:
                while logs < count:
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
                            if pos is None or pos in attempted:
                                continue
                            if self._known_pos is not None:
                                center = (pos[0] + 0.5, pos[1] + 0.5, pos[2] + 0.5)
                                if math.dist(self._known_pos, center) > effective_radius:
                                    attempted.add(pos)
                                    summary["rejected_out_of_radius"] += 1
                                    rejected_now = True
                                    continue
                            candidates.append(pos)
                    if not candidates:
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

                    remaining = _now_remaining(self.deadline)
                    goto_timeout = max(1.0, min(20.0, remaining - 1.5))
                    # y-1 — уровень земли у основания ствола: ближайшее к глазам бревно обычно
                    # на 1 выше ступней (y=65 при глазах 65.6), а goto --near 2.2 прощает ±1.
                    g = self._call("goto", {
                        "x": x, "y": max(-63, y - 1), "z": z, "near": 2.2,
                        "timeout": round(goto_timeout, 1),
                    }, cap=min(25.0, remaining))
                    if not g.ok:
                        failures += 1
                        errors.append(f"goto {list(pos)}: {g.error}")
                        if failures >= 2 and logs == 0 and raw_log_type is None:
                            fresh_type = self._resolve_log_type(None, find_radius, errors)
                            if fresh_type and fresh_type != log_type:
                                log_type = fresh_type
                                summary["log_type"] = log_type
                                attempted.clear()
                                failures = 0
                        continue
                    if isinstance(g.data, dict):
                        arrived = _vec3(g.data.get("position"))
                        if arrived is not None:
                            player_y = math.floor(arrived[1])
                            self._known_pos = arrived

                    # Danger между шагами: после перехода, перед взглядом/break.
                    self._check_danger()

                    la = self._call("look_at", {
                        "x": x + 0.5, "y": y + 0.5, "z": z + 0.5,
                    }, cap=10)
                    if not la.ok:
                        failures += 1
                        errors.append(f"look_at {list(pos)}: {la.error}")
                        if failures >= 2 and logs == 0 and raw_log_type is None:
                            fresh_type = self._resolve_log_type(None, find_radius, errors)
                            if fresh_type and fresh_type != log_type:
                                log_type = fresh_type
                                summary["log_type"] = log_type
                                attempted.clear()
                                failures = 0
                        continue

                    remaining = _now_remaining(self.deadline)
                    break_timeout = max(1.0, min(12.0, remaining - 0.8))
                    br = self._call("break", {
                        "x": x, "y": y, "z": z, "timeout": round(break_timeout, 1),
                    }, cap=min(15.0, remaining))
                    if not br.ok:
                        failures += 1
                        errors.append(f"break {list(pos)}: {br.error}")
                        if failures >= 2 and logs == 0 and raw_log_type is None:
                            fresh_type = self._resolve_log_type(None, find_radius, errors)
                            if fresh_type and fresh_type != log_type:
                                log_type = fresh_type
                                summary["log_type"] = log_type
                                attempted.clear()
                                failures = 0
                        continue

                    logs += 1
                    summary["logs_collected"] = logs
                    remaining = _now_remaining(self.deadline)
                    if remaining > 0.8:
                        collect_radius = max(1.0, min(6.0, effective_radius))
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
        wanted = ["crafting_table", "wooden_pickaxe"]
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
            if nearby:
                if _count_of(counts, "crafting_table") > 0:
                    results.append({"item": "crafting_table", "status": "already_have",
                                    "count": _count_of(counts, "crafting_table")})
                wanted = [item for item in wanted if item != "crafting_table"]
            # A carried table is not a placed table. Do not burn a full LLM turn
            # on a predictable 3x3 recipe failure; tell the agent to place it.
            if not nearby and _count_of(counts, "crafting_table") > 0 and len(wanted) > 1:
                if nearby is False:
                    return {
                        "ok": False,
                        "results": [{"item": "crafting_table", "status": "already_have",
                                     "count": _count_of(counts, "crafting_table")}],
                        "error": "place crafting_table near you before crafting 3x3 tools",
                        "stopped_reason": "needs_table_placement",
                        "needs_table_placement": True,
                    }
            for index, item in enumerate(wanted):
                # Danger между шагами: перед каждым следующим крафтом.
                self._check_danger()
                have = _count_of(counts, item)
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
                if item == "crafting_table" and res.get("ok") and index + 1 < len(wanted):
                    return {
                        "ok": False,
                        "results": results,
                        "error": "crafting_table crafted; place it near you before 3x3 tools",
                        "stopped_reason": "needs_table_placement",
                        "needs_table_placement": True,
                    }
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
                        send_msg = msg
                        if name == "interact":
                            adjusted = _door_interact_arguments(downstream, arguments, call_timeout)
                            if adjusted is not arguments:
                                send_msg = dict(msg)
                                send_params = dict(params)
                                send_params["arguments"] = adjusted
                                send_msg["params"] = send_params
                        reply = downstream.forward_tool_call(send_msg, name, call_timeout)
                        failed_targets.after(name, arguments, reply)
                        _emit(reply)
                    else:
                        _emit(_rpc_error(mid, -32602, f"Unknown tool {name}"))
                else:
                    reply = _forward(downstream, msg, call_timeout)
                    _emit(reply)
            except DownstreamTimeout as exc:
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
                                trace_file=args.trace_file, agent=agent)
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

def trace(name, args):
    if TRACE:
        with open(TRACE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": name, "args": args}) + "\n")

def text_result(obj, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(obj)}], "isError": is_error}

def handle_call(name, args):
    global inventory, events, seq, hostile_active
    trace(name, args)
    if name == "state":
        health = float(os.environ.get("FAKE_HEALTH", "20"))
        dead = health <= 0 or os.environ.get("FAKE_DEAD") == "1"
        return text_result({"screen": "dead" if dead else "playing", "player": {
            "position": [0.5, 64.0, 0.5], "block_pos": [0, 64, 0],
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
        return text_result({"selected": 1, "held": None, "counts": dict(inventory)})
    if name == "find_block":
        block = args.get("block")
        nearest = []
        if block == "crafting_table" and os.environ.get("FAKE_TABLE_NEAR") == "1":
            nearest = [{"pos": [0, 64, 1], "distance": 1.0}]
        elif block == "oak_log":
            kept = [p for p in world if p is not None]
            nearest = [{"pos": p, "distance": float(i + 1)} for i, p in enumerate(kept)]
        return text_result({"block": block, "count": len(nearest), "nearest": nearest})
    if name == "goto":
        return text_result({"ok": True, "arrived": True,
                            "position": [args.get("x"), 64.0, args.get("z")],
                            "target": [args.get("x"), args.get("y"), args.get("z")]})
    if name == "look_at":
        return text_result({"ok": True, "yaw": 0.0, "pitch": 0.0})
    if name == "break":
        if MODE == "hang_break":
            time.sleep(float(os.environ.get("FAKE_HANG_S", "3.0")))
        pos = [args.get("x"), args.get("y"), args.get("z")]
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
        return text_result({"pos": [args.get("x"), args.get("y"), args.get("z")],
                            "block": "minecraft:stone", "properties": {}})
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

        # С --allow-macros: allowlist + ровно три макроса, остальное скрыто.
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

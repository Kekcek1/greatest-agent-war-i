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
    "stop", "chat", "wait", "wait_for",
]

MACRO_TOOL_NAMES = ("macro_chop_tree", "macro_craft", "macro_make_basic_tools")

DEFAULT_CTL = Path(__file__).resolve().parent.parent / "tmp/horizon-bin/client/horizon-ctl"
DEFAULT_TIMEOUT_S = 90.0
DEFAULT_MACRO_BUDGET_S = 75.0
DEFAULT_CRAFT_WAIT_S = 6.0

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
        "Uses only normal agent tools.",
        {
            "count": {"type": "integer", "minimum": 1, "maximum": MAX_CHOP_COUNT, "default": 4,
                      "description": "how many log blocks to chop (default 4)"},
            "log_type": {"type": "string",
                         "description": "block id such as oak_log or birch_log; omit to auto-detect"},
            "radius": {"type": "integer", "minimum": 1, "maximum": 64, "default": 32,
                       "description": "find_block search radius (default 32)"},
        },
    ),
    _macro_tool_def(
        "macro_craft",
        "Craft an item through the server-side chat command `!craft <item> [count]` "
        "(2x2 anywhere; 3x3 needs a crafting table within 4 blocks). Waits briefly for the "
        "system `[craft] ...` reply. Returns concise JSON {ok, reply, crafted?, error?}.",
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
        "3x3 tools still need a crafting table PLACED within 4 blocks (this macro does not "
        "place it). Returns concise JSON {ok, results, error?}.",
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


def _pos3(value: Any) -> Optional[tuple[int, int, int]]:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        if all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in value):
            return int(value[0]), int(value[1]), int(value[2])
    return None


def _valid_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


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
                 craft_wait: float = DEFAULT_CRAFT_WAIT_S):
        self.downstream = downstream
        self.budget = max(0.3, float(budget))
        self.craft_wait = max(0.1, float(craft_wait))
        self.deadline = time.monotonic() + self.budget
        self.tool_calls = 0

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
        try:
            if not isinstance(arguments, dict):
                raise MacroValidation("arguments must be an object")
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
    def _player_y(self) -> tuple[Optional[float], str]:
        st = self._call("state", {}, cap=10)
        if not st.ok:
            return None, f"state failed: {st.error}"
        data = st.data if isinstance(st.data, dict) else {}
        screen = data.get("screen")
        player = data.get("player")
        if screen == "dead":
            rp = self._call("respawn", {}, cap=10)
            if not rp.ok:
                return None, f"respawn failed: {rp.error}"
            st = self._call("state", {}, cap=10)
            if not st.ok:
                return None, f"state failed after respawn: {st.error}"
            data = st.data if isinstance(st.data, dict) else {}
            screen = data.get("screen")
            player = data.get("player")
        if not isinstance(player, dict):
            return None, f"no player in state (screen={screen})"
        pos = player.get("position") or player.get("block_pos")
        if not (isinstance(pos, list) and len(pos) == 3 and all(_valid_number(v) for v in pos)):
            return None, "state has no player position"
        return math.floor(float(pos[1])), ""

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
        radius = _int_arg(arguments, "radius", 32, 1, 64)
        raw_log_type = arguments.get("log_type")
        log_type = None
        if raw_log_type is not None:
            log_type = _item_id(raw_log_type, "log_type")

        summary: dict[str, Any] = {
            "ok": False, "log_type": log_type, "requested": count,
            "logs_collected": 0, "items": {}, "attempts": 0,
            "errors": [], "warnings": [], "stopped_reason": None,
        }
        errors: list[str] = summary["errors"]
        warnings: list[str] = summary["warnings"]

        try:
            player_y, state_err = self._player_y()
            if player_y is None:
                summary["error"] = state_err
                summary["stopped_reason"] = "state_failed"
                return summary
            inv_before = self._call("inventory", {}, cap=12)
            if not inv_before.ok:
                summary["error"] = f"inventory failed: {inv_before.error}"
                summary["stopped_reason"] = "inventory_failed"
                return summary
            counts_before = inv_before.data.get("counts") if isinstance(inv_before.data, dict) else {}
            if not log_type:
                log_type = self._resolve_log_type(None, radius, errors)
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
                    fb = self._call("find_block", {"block": log_type, "radius": radius}, cap=20)
                    if not fb.ok:
                        errors.append(f"find_block {log_type}: {fb.error}")
                        stop_reason = "find_block_failed"
                        break
                    data = fb.data if isinstance(fb.data, dict) else {}
                    nearest = data.get("nearest")
                    candidates: list[tuple[int, int, int]] = []
                    if isinstance(nearest, list):
                        for entry in nearest:
                            if isinstance(entry, dict):
                                pos = _pos3(entry.get("pos"))
                                if pos is not None and pos not in attempted:
                                    candidates.append(pos)
                    if not candidates:
                        stop_reason = "no_more_logs"
                        break
                    pos = candidates[0]
                    attempted.add(pos)
                    if len(attempted) > max_attempts:
                        stop_reason = "too_many_failed_attempts"
                        break
                    summary["attempts"] = len(attempted)
                    x, y, z = pos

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
                        continue
                    if isinstance(g.data, dict):
                        arrived = g.data.get("position")
                        if isinstance(arrived, list) and len(arrived) == 3 and _valid_number(arrived[1]):
                            player_y = math.floor(float(arrived[1]))

                    la = self._call("look_at", {
                        "x": x + 0.5, "y": y + 0.5, "z": z + 0.5,
                    }, cap=10)
                    if not la.ok:
                        failures += 1
                        errors.append(f"look_at {list(pos)}: {la.error}")
                        continue

                    remaining = _now_remaining(self.deadline)
                    break_timeout = max(1.0, min(12.0, remaining - 0.8))
                    br = self._call("break", {
                        "x": x, "y": y, "z": z, "timeout": round(break_timeout, 1),
                    }, cap=min(15.0, remaining))
                    if not br.ok:
                        failures += 1
                        errors.append(f"break {list(pos)}: {br.error}")
                        continue

                    logs += 1
                    summary["logs_collected"] = logs
                    remaining = _now_remaining(self.deadline)
                    if remaining > 0.8:
                        co = self._call("collect", {"radius": 6}, cap=min(10.0, remaining))
                        if not co.ok:
                            warnings.append(f"collect: {co.error}")
            except MacroBudgetExceeded as exc:
                stop_reason = "time_budget"
                errors.append(str(exc))

            if failures and logs == 0 and stop_reason == "count_reached":
                stop_reason = "all_attempts_failed"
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
                    "no_logs_found": "no logs found nearby",
                    "find_block_failed": "find_block failed",
                    "time_budget": "macro time budget exhausted",
                    "all_attempts_failed": "could not reach or break any candidate log",
                }.get(stop_reason, stop_reason or "no logs collected")
            summary["errors"] = errors[-6:]
            summary["warnings"] = warnings[-4:]
            return summary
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
        for index, item in enumerate(wanted):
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
            if not res.get("ok"):
                for rest in wanted[index + 1:]:
                    if _count_of(counts, rest) > 0:
                        results.append({"item": rest, "status": "already_have",
                                        "count": _count_of(counts, rest)})
                    else:
                        results.append({"item": rest, "status": "skipped",
                                        "reason": "previous step failed"})
                break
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
              macro_budget: float, craft_wait: float) -> int:
    runner = MacroRunner(downstream, budget=macro_budget, craft_wait=craft_wait)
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
                        reply = downstream.forward_tool_call(msg, name, call_timeout)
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


def _standalone_json(downstream: Downstream, payload: str, budget: float, craft_wait: float) -> int:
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
    runner = MacroRunner(downstream, budget=budget, craft_wait=craft_wait)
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
            return _standalone_json(downstream, args.json, args.macro_budget, args.craft_wait)
        return run_proxy(downstream, args.allow_macros, args.timeout, args.macro_budget, args.craft_wait)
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
world = [[10 + i, 64, 0] for i in range(int(os.environ.get("FAKE_LOGS", "6")))]
inventory = {"minecraft:oak_log": 0}
if os.environ.get("FAKE_INV"):
    inventory = json.loads(os.environ["FAKE_INV"])
events = []
seq = 0

def trace(name, args):
    if TRACE:
        with open(TRACE, "a", encoding="utf-8") as f:
            f.write(json.dumps({"tool": name, "args": args}) + "\n")

def text_result(obj, is_error=False):
    return {"content": [{"type": "text", "text": json.dumps(obj)}], "isError": is_error}

def handle_call(name, args):
    global inventory, events, seq
    trace(name, args)
    if name == "state":
        return text_result({"screen": "playing", "player": {
            "position": [0.5, 64.0, 0.5], "block_pos": [0, 64, 0], "health": 20}})
    if name == "inventory":
        return text_result({"selected": 1, "held": None, "counts": dict(inventory)})
    if name == "find_block":
        block = args.get("block")
        nearest = []
        if block == "oak_log":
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
            time.sleep(3.0)
        pos = [args.get("x"), args.get("y"), args.get("z")]
        if pos in world:
            world[world.index(pos)] = None
            inventory["minecraft:oak_log"] = inventory.get("minecraft:oak_log", 0) + 1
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
        client = self._client(allow_macros=True)
        client.initialize()
        reply = client.call_tool("macro_make_basic_tools", {})
        summary, is_error = _tool_summary(reply)
        self.assertFalse(is_error, summary)
        self.assertTrue(summary["ok"])
        self.assertEqual([r["item"] for r in summary["results"]],
                         ["crafting_table", "wooden_pickaxe", "wooden_axe", "wooden_sword"])
        self.assertTrue(all(r["status"] == "crafted" for r in summary["results"]))
        chats = [e["args"].get("text", "") for e in self._trace_entries() if e["tool"] == "chat"]
        self.assertEqual(chats, ["!craft crafting_table 1", "!craft wooden_pickaxe 1",
                                 "!craft wooden_axe 1", "!craft wooden_sword 1"])
        self.assertEqual(client.close(), 0)

    def test_macro_make_basic_tools_skips_owned_and_stops_on_failure(self) -> None:
        client = self._client(allow_macros=True,
                              env={"FAKE_INV": json.dumps({"minecraft:crafting_table": 1}),
                                   "FAKE_MODE": "no_craft_reply"})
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

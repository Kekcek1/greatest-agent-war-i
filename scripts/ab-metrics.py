#!/usr/bin/env python3
"""Разбор логов agent-loop и сводка метрик для A/B-теста макросов.

Формат лога (`state/agent-logs/AgentNN.log`) задаётся scripts/agent-loop.py:
    [HH:MM:SS] AgentNN rc=<code> <elapsed>s
    <stdout pi, до 2000 символов>
    stderr: <stderr pi, до 800 символов>
    [HH:MM:SS] AgentNN TIMEOUT <seconds>s
    [HH:MM:SS] AgentNN ERROR <text>

Важно: agent-loop пишет только шапку хода (время окончания, rc/статус, длительность)
и усечённый stdout/stderr. Отдельных отметок времени на вызовах инструментов, токенов
и стоимости в этом формате нет. Парсер честно считает то, что есть:
- ходы, статусы, длительности, разрывы между ходами (idle) и общий wall-span;
- tool calls — только если в stdout явно встречаются маркеры `mcp__<server>__<tool>`;
- логи/крафт — из строк `[craft] crafted Nx item` или JSON-сводок (`logs_collected`,
  `items`) в stdout;
- токены/стоимость — только из JSON-полей `usage`/`total_tokens`/`cost` в stdout.
Внутри хода LLM и время MCP не разделяются (нет per-tool отметок).

Использование:
    python scripts/ab-metrics.py <logfile|dir> [<logfile|dir> ...] \
        [--trace <AgentNN-tools.jsonl> ...] [--json] [--details]
    python scripts/ab-metrics.py --self-test

Трасса (agent-macros.py --trace-file) даёт фактические tool_calls/тайминги; связка с логом
приблизительная: ts переводится в локальное время суток и пересекается с окнами ходов
[конец-длительность, конец] (часовой пояс отчёта = часовой пояс агентов). llm_gap_s —
оценка «LLM + оверхед» = длительность хода минус tool-time внутри хода.
"""
from __future__ import annotations

import argparse
import json
import math
import re
import sys
import time
import unittest
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Optional

HEADER_RC = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s+(\S+)\s+rc=(-?\d+)\s+(\d+(?:\.\d+)?)s\s*$")
HEADER_TIMEOUT = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s+(\S+)\s+TIMEOUT\s+(\d+(?:\.\d+)?)s\s*$")
HEADER_ERROR = re.compile(r"^\[(\d{2}):(\d{2}):(\d{2})\]\s+(\S+)\s+ERROR(?:\s+(.*))?$")
TOOL_MARKER = re.compile(r"\bmcp__[A-Za-z0-9_]+__([a-z0-9_]+)\b")
CRAFT_LINE = re.compile(r"\[craft\] crafted\s+(\d+)x\s+([A-Za-z0-9_:]+)")
TOKENS_TEXT = re.compile(r"\b(?:total_tokens|tokens)\s*[=:]\s*(\d+)\b", re.IGNORECASE)

LOG_SUFFIXES = ("_log", "_stem")


def _parse_clock(h: str, m: str, s: str) -> int:
    return int(h) * 3600 + int(m) * 60 + int(s)


def _is_num(v: Any) -> bool:
    return isinstance(v, (int, float)) and not isinstance(v, bool)


def _strip_ns(item: str) -> str:
    text = item.strip().lower()
    return text[len("minecraft:"):] if text.startswith("minecraft:") else text


def _is_log_item(item: str) -> bool:
    base = _strip_ns(item)
    return any(base.endswith(suffix) for suffix in LOG_SUFFIXES)


def _extract_json_objects(text: str) -> list[dict]:
    decoder = json.JSONDecoder()
    objects: list[dict] = []
    index = 0
    length = len(text)
    while index < length:
        start = text.find("{", index)
        if start < 0:
            break
        try:
            obj, end = decoder.raw_decode(text, start)
        except ValueError:
            index = start + 1
            continue
        if isinstance(obj, dict):
            objects.append(obj)
        index = max(end, start + 1)
    return objects


def _usage_from_object(obj: dict) -> tuple[Optional[int], Optional[float]]:
    usage = obj.get("usage") if isinstance(obj.get("usage"), dict) else None
    source = usage if usage is not None else obj
    tokens: Optional[int] = None
    for key in ("total_tokens", "totalTokens"):
        if _is_num(source.get(key)):
            tokens = int(source[key])
            break
    if tokens is None:
        input_keys = ("input_tokens", "prompt_tokens", "inputTokens", "promptTokens")
        output_keys = ("output_tokens", "completion_tokens", "outputTokens", "completionTokens")
        inp = next((source[k] for k in input_keys if _is_num(source.get(k))), None)
        out = next((source[k] for k in output_keys if _is_num(source.get(k))), None)
        if inp is not None or out is not None:
            tokens = int((inp or 0) + (out or 0))
    if tokens is None and usage is not None and _is_num(usage.get("tokens")):
        tokens = int(usage["tokens"])
    cost: Optional[float] = None
    for key in ("cost_usd", "total_cost_usd", "total_cost", "totalCost", "cost"):
        if _is_num(source.get(key)):
            cost = float(source[key])
            break
    if cost is None and usage is not None:
        for key in ("cost_usd", "total_cost_usd", "cost"):
            if _is_num(usage.get(key)):
                cost = float(usage[key])
                break
    return tokens, cost


@dataclass
class Turn:
    agent: str
    status: str  # ok | failed_rc | timeout | error
    rc: Optional[int]
    end_abs: float
    duration_s: Optional[float]
    start_abs: float = 0.0
    gap_before_s: float = 0.0
    output: str = ""
    stderr: str = ""
    error_message: str = ""
    tool_counts: dict[str, int] = field(default_factory=dict)
    crafted: dict[str, int] = field(default_factory=dict)
    logs_collected: int = 0
    tokens: Optional[int] = None
    cost_usd: Optional[float] = None


@dataclass
class FileReport:
    path: Path
    turns: list[Turn]
    wall_span_s: float


@dataclass
class TraceEntry:
    ts_ms: int
    tool: str
    ms: float
    ok: bool
    agent: Optional[str]


def parse_trace_file(path: Path) -> tuple[list[TraceEntry], int]:
    """Прочитать JSONL-трассу agent-macros; вернуть (записи, число битых строк)."""
    text = path.read_text(encoding="utf-8", errors="replace")
    entries: list[TraceEntry] = []
    bad = 0
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            bad += 1
            continue
        if not isinstance(obj, dict):
            bad += 1
            continue
        ts = obj.get("ts")
        tool = obj.get("tool")
        ms = obj.get("ms")
        ok = obj.get("ok")
        agent = obj.get("agent")
        if (not _is_num(ts) or not isinstance(tool, str) or not tool
                or not _is_num(ms) or ms < 0 or not isinstance(ok, bool)):
            bad += 1
            continue
        agent_value = agent.strip() if isinstance(agent, str) and agent.strip() else None
        entries.append(TraceEntry(ts_ms=int(ts), tool=tool, ms=float(ms), ok=ok, agent=agent_value))
    return entries, bad


def _trace_time_of_day(ts_ms: int) -> float:
    """Локальное время суток момента ts (как time.strftime('%H:%M:%S') в agent-loop)."""
    seconds = ts_ms / 1000.0
    lt = time.localtime(seconds)
    return lt.tm_hour * 3600 + lt.tm_min * 60 + lt.tm_sec + (seconds - math.floor(seconds))


def trace_overlap_s(turn: Turn, entry: TraceEntry) -> float:
    """Пересечение интервала tool-вызова [ts-ms, ts] с окном хода (в секундах)."""
    if entry.agent and turn.agent and entry.agent != turn.agent:
        return 0.0
    end_tod = _trace_time_of_day(entry.ts_ms)
    # Сдвигаем время суток трассы к окну хода на целые сутки (переход через полночь).
    days = round((turn.end_abs - end_tod) / 86400.0)
    end = end_tod + days * 86400.0
    start = end - entry.ms / 1000.0
    return max(0.0, min(turn.end_abs, end) - max(turn.start_abs, start))


def _analyze_body(turn: Turn) -> None:
    text = turn.output
    if not text:
        return
    counts: dict[str, int] = {}
    for name in TOOL_MARKER.findall(text):
        counts[name] = counts.get(name, 0) + 1
    turn.tool_counts = counts

    crafted: dict[str, int] = {}
    for amount, item in CRAFT_LINE.findall(text):
        key = _strip_ns(item)
        crafted[key] = crafted.get(key, 0) + int(amount)
    turn.crafted = crafted

    logs = 0
    tokens: Optional[int] = None
    cost: Optional[float] = None
    for obj in _extract_json_objects(text):
        if type(obj.get("logs_collected")) is int:
            logs += int(obj["logs_collected"])
        else:
            items = obj.get("items")
            if isinstance(items, dict):
                for item, delta in items.items():
                    if isinstance(item, str) and _is_num(delta) and delta > 0 and _is_log_item(item):
                        logs += int(delta)
        obj_tokens, obj_cost = _usage_from_object(obj)
        if obj_tokens is not None:
            tokens = (tokens or 0) + obj_tokens
        if obj_cost is not None:
            cost = (cost or 0.0) + obj_cost
    if tokens is None:
        match = TOKENS_TEXT.search(text)
        if match:
            tokens = int(match.group(1))
    turn.logs_collected = logs
    turn.tokens = tokens
    turn.cost_usd = cost


def parse_log_text(text: str, path: Path) -> FileReport:
    turns: list[Turn] = []
    current: Optional[dict] = None
    output_lines: list[str] = []
    stderr_lines: list[str] = []
    in_stderr = False
    offset = 0
    last_end_abs: Optional[float] = None

    def finish() -> None:
        nonlocal current, output_lines, stderr_lines, in_stderr
        if current is None:
            return
        turn = Turn(
            agent=current["agent"],
            status=current["status"],
            rc=current["rc"],
            end_abs=current["end_abs"],
            duration_s=current["duration_s"],
            output="\n".join(output_lines),
            stderr="\n".join(stderr_lines),
            error_message=current.get("error_message", ""),
        )
        _analyze_body(turn)
        turns.append(turn)
        current = None
        output_lines = []
        stderr_lines = []
        in_stderr = False

    for raw_line in text.splitlines():
        line = raw_line.rstrip("\r")
        stripped = line.strip()
        m = HEADER_RC.match(stripped)
        if m:
            finish()
            raw = _parse_clock(m.group(1), m.group(2), m.group(3))
            if last_end_abs is not None and raw + offset < last_end_abs - 43200:
                offset += 86400
            end_abs = raw + offset
            last_end_abs = end_abs
            rc = int(m.group(5))
            current = {
                "agent": m.group(4), "status": "ok" if rc == 0 else "failed_rc",
                "rc": rc, "end_abs": end_abs, "duration_s": float(m.group(6)),
            }
            continue
        m = HEADER_TIMEOUT.match(stripped)
        if m:
            finish()
            raw = _parse_clock(m.group(1), m.group(2), m.group(3))
            if last_end_abs is not None and raw + offset < last_end_abs - 43200:
                offset += 86400
            end_abs = raw + offset
            last_end_abs = end_abs
            current = {
                "agent": m.group(4), "status": "timeout", "rc": None,
                "end_abs": end_abs, "duration_s": float(m.group(5)),
            }
            continue
        m = HEADER_ERROR.match(stripped)
        if m:
            finish()
            raw = _parse_clock(m.group(1), m.group(2), m.group(3))
            if last_end_abs is not None and raw + offset < last_end_abs - 43200:
                offset += 86400
            end_abs = raw + offset
            last_end_abs = end_abs
            current = {
                "agent": m.group(4), "status": "error", "rc": None,
                "end_abs": end_abs, "duration_s": None,
                "error_message": (m.group(5) or "").strip(),
            }
            continue
        if current is None:
            continue  # строки до первой шапки (например, старый мусор) игнорируем
        if line.startswith("stderr:"):
            in_stderr = True
            stderr_lines.append(line[len("stderr:"):].lstrip())
        elif in_stderr:
            stderr_lines.append(line)
        else:
            output_lines.append(line)
    finish()

    # Старты, разрывы между ходами (по каждому агенту отдельно) и wall-span.
    last_end_by_agent: dict[str, float] = {}
    min_start: Optional[float] = None
    max_end: Optional[float] = None
    for turn in turns:
        turn.start_abs = turn.end_abs - turn.duration_s if turn.duration_s is not None else turn.end_abs
        previous = last_end_by_agent.get(turn.agent)
        if previous is not None:
            turn.gap_before_s = max(0.0, turn.start_abs - previous)
        last_end_by_agent[turn.agent] = turn.end_abs
        min_start = turn.start_abs if min_start is None else min(min_start, turn.start_abs)
        max_end = turn.end_abs if max_end is None else max(max_end, turn.end_abs)
    wall = (max_end - min_start) if (min_start is not None and max_end is not None) else 0.0
    return FileReport(path=path, turns=turns, wall_span_s=max(0.0, wall))


def parse_log_file(path: Path) -> FileReport:
    text = path.read_text(encoding="utf-8", errors="replace")
    return parse_log_text(text, path)


def summarize_turns(turns: list[Turn], wall_span_s: float, *,
                    trace_entries: Optional[list[TraceEntry]] = None,
                    trace_files: int = 0) -> dict[str, Any]:
    total = len(turns)
    ok = sum(1 for t in turns if t.status == "ok")
    rc_failed = sum(1 for t in turns if t.status == "failed_rc")
    timeouts = sum(1 for t in turns if t.status == "timeout")
    errors = sum(1 for t in turns if t.status == "error")
    durations = [t.duration_s for t in turns if t.duration_s is not None]
    active = sum(durations)
    avg = (active / len(durations)) if durations else None
    longest = max(durations) if durations else None
    idle = sum(t.gap_before_s for t in turns)

    marker_tools: dict[str, int] = {}
    for t in turns:
        for name, count in t.tool_counts.items():
            marker_tools[name] = marker_tools.get(name, 0) + count
    crafted: dict[str, int] = {}
    for t in turns:
        for item, amount in t.crafted.items():
            crafted[item] = crafted.get(item, 0) + amount

    tokens = None
    cost = None
    for t in turns:
        if t.tokens is not None:
            tokens = (tokens or 0) + t.tokens
        if t.cost_usd is not None:
            cost = (cost or 0.0) + t.cost_usd

    entries = list(trace_entries or [])
    has_trace = trace_files > 0
    if has_trace:
        tools: dict[str, int] = {}
        for entry in entries:
            tools[entry.tool] = tools.get(entry.tool, 0) + 1
        tool_calls = len(entries)
        tool_time_s: Optional[float] = sum(entry.ms for entry in entries) / 1000.0
        avg_tool_ms: Optional[float] = (sum(entry.ms for entry in entries) / len(entries)) if entries else None
        max_tool_ms: Optional[float] = max((entry.ms for entry in entries), default=None)
        tool_calls_failed: Optional[int] = sum(1 for entry in entries if not entry.ok)
        in_turns = 0.0
        llm_gap = 0.0
        for turn in turns:
            if turn.duration_s is None:
                continue
            overlap = min(turn.duration_s, sum(trace_overlap_s(turn, entry) for entry in entries))
            in_turns += overlap
            llm_gap += max(0.0, turn.duration_s - overlap)
        source = "trace"
        marker_total = sum(marker_tools.values())
    else:
        tools = marker_tools
        tool_calls = sum(marker_tools.values())
        marker_total = tool_calls
        tool_time_s = None
        avg_tool_ms = None
        max_tool_ms = None
        tool_calls_failed = None
        in_turns = None
        llm_gap = None
        source = "stdout_markers" if tool_calls else "none"

    return {
        "turns": total,
        "ok_turns": ok,
        "failed_turns": total - ok,
        "rc_failed": rc_failed,
        "timeouts": timeouts,
        "errors": errors,
        "active_turn_s": round(active, 2),
        "avg_turn_s": round(avg, 2) if avg is not None else None,
        "max_turn_s": round(longest, 2) if longest is not None else None,
        "idle_gap_s": round(idle, 2),
        "wall_span_s": round(wall_span_s, 2),
        "turns_per_min": round(total / (wall_span_s / 60.0), 2) if wall_span_s > 0 else None,
        "trace_files": trace_files,
        "tool_calls_source": source,
        "tool_calls": tool_calls,
        "tool_counts": dict(sorted(tools.items())),
        "tool_calls_failed": tool_calls_failed,
        "tool_time_s": round(tool_time_s, 2) if tool_time_s is not None else None,
        "avg_tool_ms": round(avg_tool_ms, 1) if avg_tool_ms is not None else None,
        "max_tool_ms": round(max_tool_ms, 1) if max_tool_ms is not None else None,
        "tool_time_in_turns_s": round(in_turns, 2) if in_turns is not None else None,
        "llm_gap_s": round(llm_gap, 2) if llm_gap is not None else None,
        "visible_marker_tool_calls": marker_total,
        "logs_collected": sum(t.logs_collected for t in turns),
        "crafted_items": dict(sorted(crafted.items())),
        "tokens": tokens,
        "cost_usd": round(cost, 4) if cost is not None else None,
    }


def summarize_file(report: FileReport, trace_entries: Optional[list[TraceEntry]] = None,
                   trace_files: int = 0) -> dict[str, Any]:
    return summarize_turns(report.turns, report.wall_span_s,
                           trace_entries=trace_entries, trace_files=trace_files)


def _entries_for_report(report: FileReport, entries: list[TraceEntry]) -> list[TraceEntry]:
    agents = {t.agent for t in report.turns}
    matched: list[TraceEntry] = []
    for entry in entries:
        if entry.agent is not None:
            if entry.agent in agents:
                matched.append(entry)
        elif any(trace_overlap_s(t, entry) > 0 for t in report.turns):
            matched.append(entry)
    return matched


def summarize_arm(reports: list[FileReport], details: bool = False, *,
                  trace_entries: Optional[list[TraceEntry]] = None,
                  trace_files: int = 0) -> dict[str, Any]:
    all_turns: list[Turn] = []
    for report in reports:
        all_turns.extend(report.turns)
    wall = max((r.wall_span_s for r in reports), default=0.0)
    entries = list(trace_entries or [])
    metrics = summarize_turns(all_turns, wall, trace_entries=entries, trace_files=trace_files)
    out: dict[str, Any] = dict(metrics)
    out["files"] = len(reports)
    agents_out: dict[str, Any] = {}
    for report in reports:
        # Для per-agent разреза используем трассу только этого агента (по agent или окну времени).
        file_trace = _entries_for_report(report, entries) if trace_files else []
        file_has_trace = 1 if trace_files and file_trace else 0
        agents_out[report.path.name] = summarize_file(report, file_trace, file_has_trace)
    out["agents"] = agents_out
    if details:
        details_list = []
        for t in all_turns:
            item: dict[str, Any] = {
                "agent": t.agent,
                "status": t.status,
                "rc": t.rc,
                "duration_s": t.duration_s,
                "gap_before_s": round(t.gap_before_s, 2),
                "tool_counts": t.tool_counts,
                "logs_collected": t.logs_collected,
                "crafted": t.crafted,
                "tokens": t.tokens,
            }
            if trace_files:
                if t.duration_s is not None:
                    overlap = min(t.duration_s, sum(trace_overlap_s(t, e) for e in entries))
                    item["tool_time_s"] = round(overlap, 2)
                    item["llm_gap_s"] = round(max(0.0, t.duration_s - overlap), 2)
                else:
                    item["tool_time_s"] = None
                    item["llm_gap_s"] = None
                item["tool_calls"] = sum(1 for e in entries if trace_overlap_s(t, e) > 0)
            details_list.append(item)
        out["turns_detail"] = details_list
    return out


@dataclass
class ArmInput:
    label: str
    files: list[Path]
    roots: list[Path]  # resolved каталоги для привязки --trace и авто-поиска
    dirs: list[Path]   # только входные каталоги (авто-поиск *-tools.jsonl)


def expand_inputs(paths: list[str]) -> list[ArmInput]:
    arms: list[ArmInput] = []
    used: dict[str, int] = {}
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files = sorted(p for p in path.iterdir() if p.is_file() and p.suffix == ".log")
            if not files:
                files = sorted(p for p in path.rglob("*.log") if p.is_file())
            label = path.name or str(path)
            roots = [path.resolve()]
            dirs = [path.resolve()]
        elif path.is_file():
            files = [path]
            label = path.stem
            roots = [path.resolve().parent]
            dirs = []
        else:
            raise FileNotFoundError(f"log path not found: {raw}")
        if not files:
            raise FileNotFoundError(f"no .log files under: {raw}")
        used[label] = used.get(label, 0) + 1
        if used[label] > 1:
            label = f"{label}-{used[label]}"
        arms.append(ArmInput(label=label, files=files, roots=roots, dirs=dirs))
    return arms


def _expand_trace_paths(trace_paths: list[str]) -> list[Path]:
    files: list[Path] = []
    seen: set[Path] = set()
    for raw in trace_paths:
        path = Path(raw)
        candidates: list[Path]
        if path.is_dir():
            candidates = sorted(p for p in path.glob("*-tools.jsonl") if p.is_file())
            if not candidates:
                candidates = sorted(p for p in path.glob("*.jsonl") if p.is_file())
            if not candidates:
                raise FileNotFoundError(f"no trace .jsonl files under: {raw}")
        elif path.is_file():
            candidates = [path]
        else:
            raise FileNotFoundError(f"trace path not found: {raw}")
        for candidate in candidates:
            resolved = candidate.resolve()
            if resolved not in seen:
                seen.add(resolved)
                files.append(candidate)
    return files


def _fmt(value: Any, digits: int = 1) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return f"{value:.{digits}f}"
    return str(value)


def _print_arm_block(name: str, summary: dict[str, Any]) -> None:
    print(f"=== {name} ===")
    print(f"  files: {summary['files']}  turns: {summary['turns']} "
          f"(ok {summary['ok_turns']}, rc_failed {summary['rc_failed']}, "
          f"timeout {summary['timeouts']}, error {summary['errors']})")
    print(f"  time: active_turn {_fmt(summary['active_turn_s'])}s "
          f"(avg {_fmt(summary['avg_turn_s'])}s, max {_fmt(summary['max_turn_s'])}s), "
          f"idle_gaps {_fmt(summary['idle_gap_s'])}s, wall_span {_fmt(summary['wall_span_s'])}s, "
          f"turns/min {_fmt(summary['turns_per_min'], 2)}")
    if summary.get("tool_calls_source") == "trace":
        failed = summary.get("tool_calls_failed") or 0
        failed_text = f", failed {failed}" if failed else ""
        print(f"  tool_calls: {summary['tool_calls']} (trace{summary['trace_files']} file(s){failed_text}), "
              f"tool_time {_fmt(summary['tool_time_s'])}s "
              f"(avg {_fmt(summary['avg_tool_ms'])}ms, max {_fmt(summary['max_tool_ms'])}ms), "
              f"in_turns {_fmt(summary['tool_time_in_turns_s'])}s, "
              f"llm_gap {_fmt(summary['llm_gap_s'])}s")
        print(f"  tool_counts: {summary['tool_counts']}")
    else:
        print(f"  tool_calls (visible mcp__ markers): {summary['tool_calls']} {summary['tool_counts'] or ''}".rstrip())
        print("  tool_time: n/a (no --trace / *-tools.jsonl)")
    crafted = summary["crafted_items"]
    print(f"  collected: logs {summary['logs_collected']}"
          f"{', crafted ' + str(crafted) if crafted else ''}")
    cost = f"{summary['cost_usd']:.4f} USD" if summary["cost_usd"] is not None else "n/a"
    print(f"  tokens: {_fmt(summary['tokens'])}  cost: {cost}")
    if summary.get("tool_calls_source") == "trace":
        print("  note: llm_gap = sum(turn_duration - trace tool time inside turn window); "
              "approximate clock join, same local timezone assumed")
    else:
        print("  note: active_turn includes LLM+MCP; per-tool timestamps and usage are not in agent-loop logs")


def _print_table(arms: list[tuple[str, dict[str, Any]]]) -> None:
    headers = ["arm", "turns", "ok", "timeout", "err", "active_s", "avg_s", "max_s",
               "wall_s", "idle_s", "tools", "tool_t", "tool_ms", "llm_gap",
               "logs", "crafted", "tokens"]
    rows = []
    for name, m in arms:
        avg_ms = m.get("avg_tool_ms")
        rows.append([
            name, str(m["turns"]), str(m["ok_turns"]), str(m["timeouts"]), str(m["errors"]),
            _fmt(m["active_turn_s"]), _fmt(m["avg_turn_s"]), _fmt(m["max_turn_s"]),
            _fmt(m["wall_span_s"]), _fmt(m["idle_gap_s"]), str(m["tool_calls"]),
            _fmt(m.get("tool_time_s")), _fmt(avg_ms), _fmt(m.get("llm_gap_s")),
            str(m["logs_collected"]), str(sum(m["crafted_items"].values())), _fmt(m["tokens"]),
        ])
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    print("  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))))
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))


def build_report(paths: list[str], details: bool = False,
                 trace_paths: Optional[list[str]] = None) -> tuple[dict[str, Any], list[tuple[str, dict[str, Any]]]]:
    arm_inputs = expand_inputs(paths)
    explicit_files = _expand_trace_paths(list(trace_paths or []))
    reports_by_label = {arm.label: [parse_log_file(p) for p in arm.files] for arm in arm_inputs}
    trace_files_by_label: dict[str, list[Path]] = {arm.label: [] for arm in arm_inputs}
    external_files_by_label: dict[str, set[Path]] = {arm.label: set() for arm in arm_inputs}
    entries_by_label: dict[str, list[TraceEntry]] = {arm.label: [] for arm in arm_inputs}
    malformed_by_label: dict[str, int] = {arm.label: 0 for arm in arm_inputs}

    def add_file(label: str, path: Path) -> None:
        resolved = path.resolve()
        if resolved not in [p.resolve() for p in trace_files_by_label[label]]:
            trace_files_by_label[label].append(path)

    # 1) Автоопределение трасс рядом с логами: <dir>/*-tools.jsonl или <log-stem>-tools.jsonl.
    for arm in arm_inputs:
        for directory in arm.dirs:
            for candidate in sorted(directory.glob("*-tools.jsonl")):
                if candidate.is_file():
                    add_file(arm.label, candidate)
        for log_file in arm.files:
            sibling = log_file.with_name(log_file.stem + "-tools.jsonl")
            if sibling.is_file():
                add_file(arm.label, sibling)

    # 2) Явные --trace: привязываем по каталогу руки; при одной руке — к ней;
    #    иначе несвязанные записи раскладываем по окнам времени ходов.
    unattached_files: list[Path] = []
    for trace_file in explicit_files:
        resolved = trace_file.resolve()
        owners = [
            arm.label for arm in arm_inputs
            if any(root == resolved or root in resolved.parents for root in arm.roots)
        ]
        if owners:
            add_file(owners[0], trace_file)
        elif len(arm_inputs) == 1:
            add_file(arm_inputs[0].label, trace_file)
        else:
            unattached_files.append(trace_file)

    for arm in arm_inputs:
        for trace_file in trace_files_by_label[arm.label]:
            entries, bad = parse_trace_file(trace_file)
            entries_by_label[arm.label].extend(entries)
            malformed_by_label[arm.label] += bad

    unmatched_trace_entries = 0
    for trace_file in unattached_files:
        entries, bad = parse_trace_file(trace_file)
        contributing: set[str] = set()
        for entry in entries:
            owner = None
            for arm in arm_inputs:
                if any(trace_overlap_s(t, entry) > 0
                       for report in reports_by_label[arm.label] for t in report.turns):
                    owner = arm.label
                    break
            if owner is not None:
                entries_by_label[owner].append(entry)
                contributing.add(owner)
            else:
                unmatched_trace_entries += 1
        for label in contributing:
            external_files_by_label[label].add(trace_file.resolve())
            malformed_by_label[label] += bad

    arms_out: dict[str, Any] = {}
    ordered: list[tuple[str, dict[str, Any]]] = []
    for arm in arm_inputs:
        reports = reports_by_label[arm.label]
        trace_files_count = len(trace_files_by_label[arm.label]) + len(external_files_by_label[arm.label])
        summary = summarize_arm(reports, details=details,
                                trace_entries=entries_by_label[arm.label],
                                trace_files=trace_files_count)
        if trace_files_count:
            summary["trace_malformed_lines"] = malformed_by_label[arm.label]
        arms_out[arm.label] = summary
        ordered.append((arm.label, summary))
    report: dict[str, Any] = {"arms": arms_out}
    if unmatched_trace_entries:
        report["unmatched_trace_entries"] = unmatched_trace_entries
    return report, ordered


def main(argv: Optional[list[str]] = None) -> int:
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "replace")):
        try:
            stream.reconfigure(encoding="utf-8", errors=errors)  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("logs", nargs="*", help="лог-файлы agent-loop или каталоги с *.log")
    parser.add_argument("--trace", action="append", default=[], metavar="FILE",
                        help="JSONL-трасса agent-macros --trace-file (файл или каталог), можно повторять; "
                             "в каталогах рук *-tools.jsonl подхватываются автоматически")
    parser.add_argument("--json", action="store_true", help="вывести структурированный JSON")
    parser.add_argument("--details", action="store_true", help="добавить per-turn детали в JSON")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    if args.self_test:
        suite = unittest.TestLoader().loadTestsFromTestCase(AbMetricsTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1
    if not args.logs:
        parser.error("укажи лог-файлы или каталоги (например, state/agent-logs)")
    try:
        report, ordered = build_report(args.logs, details=args.details, trace_paths=args.trace)
    except FileNotFoundError as exc:
        print(f"ab-metrics: {exc}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(report, ensure_ascii=False, indent=2))
        return 0
    for name, summary in ordered:
        _print_arm_block(name, summary)
    if len(ordered) > 1:
        print()
        _print_table(ordered)
    return 0


# ---------------------------------------------------------------------------
# Тесты на синтетических логах ровно в формате agent-loop.py.
# ---------------------------------------------------------------------------

class AbMetricsTests(unittest.TestCase):
    def test_parse_agent_loop_log_format(self) -> None:
        log = "\n".join([
            "[10:00:05] Agent01 rc=0 5.0s",
            "Срубил пару брёвен, иду дальше.",
            "[10:00:25] Agent01 rc=0 3.0s",
            "mcp__horizon_agent01__find_block ok",
            "mcp__horizon_agent01__break ok",
            "mcp__horizon_agent01__break ok",
            "[craft] crafted 4x oak_planks",
            "{\"ok\":true,\"logs_collected\":2,\"items\":{\"minecraft:oak_log\":2}}",
            "{\"usage\":{\"input_tokens\":100,\"output_tokens\":20,\"cost_usd\":0.0012}}",
            "stderr: warning line",
            "second stderr line",
            "[10:02:30] Agent01 TIMEOUT 120s",
            "[10:03:00] Agent01 rc=1 2.0s",
            "boom",
            "[10:03:10] Agent01 ERROR connection reset",
        ]) + "\n"
        report = parse_log_text(log, Path("Agent01.log"))
        self.assertEqual(len(report.turns), 5)
        self.assertEqual(report.wall_span_s, 190.0)
        metrics = summarize_file(report)
        self.assertEqual(metrics["turns"], 5)
        self.assertEqual(metrics["ok_turns"], 2)
        self.assertEqual(metrics["failed_turns"], 3)
        self.assertEqual(metrics["rc_failed"], 1)
        self.assertEqual(metrics["timeouts"], 1)
        self.assertEqual(metrics["errors"], 1)
        self.assertAlmostEqual(metrics["active_turn_s"], 130.0)
        self.assertAlmostEqual(metrics["avg_turn_s"], 32.5)
        self.assertAlmostEqual(metrics["max_turn_s"], 120.0)
        self.assertAlmostEqual(metrics["idle_gap_s"], 60.0)
        self.assertAlmostEqual(metrics["wall_span_s"], 190.0)
        self.assertEqual(metrics["tool_calls"], 3)
        self.assertEqual(metrics["tool_counts"], {"break": 2, "find_block": 1})
        self.assertEqual(metrics["logs_collected"], 2)
        self.assertEqual(metrics["crafted_items"], {"oak_planks": 4})
        self.assertEqual(metrics["tokens"], 120)
        self.assertAlmostEqual(metrics["cost_usd"], 0.0012)
        # stderr не попадает в output и не считается инструментом/токенами.
        second = report.turns[1]
        self.assertIn("warning line", second.stderr)
        self.assertNotIn("warning line", second.output)
        # ERROR-ход не имеет длительности, но участвует в времени как точка.
        last = report.turns[-1]
        self.assertIsNone(last.duration_s)
        self.assertEqual(last.gap_before_s, 10.0)
        self.assertEqual(last.error_message, "connection reset")

    def test_midnight_rollover_and_multi_agent_gaps(self) -> None:
        log = "\n".join([
            "[23:59:58] Agent01 rc=0 2.0s",
            "a",
            "[00:00:10] Agent01 rc=0 2.0s",
            "b",
            "[00:00:12] Agent02 rc=0 1.0s",
            "c",
        ]) + "\n"
        report = parse_log_text(log, Path("Agent01.log"))
        metrics = summarize_file(report)
        self.assertEqual(metrics["turns"], 3)
        self.assertEqual(metrics["tool_calls"], 0)
        # Agent01: первый ход 23:59:56..23:59:58, второй 00:00:08..00:00:10 -> gap 10.
        # Agent02: первый ход для своего агента -> gap 0 (не сравниваем с Agent01).
        self.assertAlmostEqual(report.turns[1].gap_before_s, 10.0)
        self.assertAlmostEqual(report.turns[2].gap_before_s, 0.0)
        self.assertAlmostEqual(metrics["idle_gap_s"], 10.0)
        self.assertAlmostEqual(metrics["wall_span_s"], 16.0)

    def test_items_json_and_token_variants(self) -> None:
        log = "\n".join([
            "[12:00:05] Agent02 rc=0 5.0s",
            "{\"items\":{\"minecraft:birch_log\":3,\"minecraft:stick\":4}}",
            "total_tokens: 42",
            "[12:00:15] Agent02 rc=0 1.0s",
            "{\"usage\":{\"prompt_tokens\":10,\"completion_tokens\":5}}",
        ]) + "\n"
        metrics = summarize_file(parse_log_text(log, Path("Agent02.log")))
        self.assertEqual(metrics["logs_collected"], 3)
        self.assertEqual(metrics["tokens"], 57)
        self.assertIsNone(metrics["cost_usd"])
        self.assertEqual(metrics["tool_calls"], 0)

    def test_malformed_and_empty_log(self) -> None:
        report = parse_log_text("garbage\n[bad] line\n", Path("x.log"))
        self.assertEqual(report.turns, [])
        metrics = summarize_file(report)
        self.assertEqual(metrics["turns"], 0)
        self.assertEqual(metrics["active_turn_s"], 0.0)
        self.assertEqual(metrics["avg_turn_s"], None)
        self.assertEqual(metrics["tool_calls"], 0)

    def test_arm_aggregation_directory_and_json_cli(self) -> None:
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ab-metrics-test-") as tmp:
            arm1 = Path(tmp) / "arm1-logs"
            arm2 = Path(tmp) / "arm2-logs"
            arm1.mkdir()
            arm2.mkdir()
            (arm1 / "Agent01.log").write_text(
                "[10:00:05] Agent01 rc=0 5.0s\nСрубил 1 бревно.\n"
                "[10:00:25] Agent01 rc=0 3.0s\nmcp__horizon_agent01__break ok\n", encoding="utf-8")
            (arm2 / "Agent01.log").write_text(
                "[10:00:05] Agent01 rc=0 4.0s\nmcp__horizon_agent01__macro_chop_tree ok\n"
                "{\"ok\":true,\"logs_collected\":4,\"items\":{\"minecraft:oak_log\":4}}\n", encoding="utf-8")
            script = Path(__file__).resolve()
            proc = subprocess.run(
                [sys.executable, str(script), str(arm1), str(arm2), "--json"],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(set(data["arms"]), {"arm1-logs", "arm2-logs"})
            m1 = data["arms"]["arm1-logs"]
            m2 = data["arms"]["arm2-logs"]
            self.assertEqual(m1["turns"], 2)
            self.assertEqual(m1["tool_calls"], 1)
            self.assertEqual(m2["logs_collected"], 4)
            self.assertEqual(m2["tool_counts"], {"macro_chop_tree": 1})
            self.assertEqual(m2["files"], 1)
            self.assertIn("Agent01.log", m2["agents"])
            # Текстовый вывод тоже работает и печатает сравнительную таблицу.
            proc2 = subprocess.run(
                [sys.executable, str(script), str(arm1), str(arm2)],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            self.assertEqual(proc2.returncode, 0, proc2.stderr)
            self.assertIn("arm1-logs", proc2.stdout)
            self.assertIn("arm2-logs", proc2.stdout)
            self.assertIn("tool_calls", proc2.stdout)

    def test_trace_file_merge_and_llm_gap(self) -> None:
        import subprocess
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ab-metrics-trace-test-") as tmp:
            arm = Path(tmp) / "arm1"
            arm.mkdir()
            log = arm / "Agent01.log"
            log.write_text(
                "[10:00:05] Agent01 rc=0 5.0s\nСрубил бревно.\n"
                "[10:01:25] Agent01 rc=0 3.0s\nСкрафтил доски.\n", encoding="utf-8")
            trace = arm / "Agent01-tools.jsonl"
            lines = [
                {"ts": _local_ts_ms(10, 0, 2), "tool": "find_block", "ms": 1000.0, "ok": True, "agent": "Agent01"},
                {"ts": _local_ts_ms(10, 0, 4), "tool": "goto", "ms": 1500.0, "ok": True, "agent": "Agent01"},
                {"ts": _local_ts_ms(10, 1, 24), "tool": "chat", "ms": 1000.0, "ok": True, "agent": "Agent01"},
                {"ts": _local_ts_ms(10, 0, 30), "tool": "collect", "ms": 500.0, "ok": False, "agent": "Agent01"},
                # Чужой агент в том же окне не должен уменьшать llm_gap Agent01.
                {"ts": _local_ts_ms(10, 0, 3), "tool": "break", "ms": 1000.0, "ok": True, "agent": "Agent02"},
            ]
            trace.write_text(
                "\n".join(json.dumps(line) for line in lines) + "\nnot json\n{\"ts\":1,\"tool\":\"x\"}\n",
                encoding="utf-8")
            report, _ordered = build_report([str(arm)], details=True)
            m = report["arms"]["arm1"]
            self.assertEqual(m["trace_files"], 1)
            self.assertEqual(m["tool_calls_source"], "trace")
            self.assertEqual(m["trace_malformed_lines"], 2)
            self.assertEqual(m["tool_calls"], 5)
            self.assertEqual(m["tool_calls_failed"], 1)
            self.assertEqual(m["tool_counts"],
                             {"break": 1, "chat": 1, "collect": 1, "find_block": 1, "goto": 1})
            self.assertAlmostEqual(m["tool_time_s"], 5.0)
            self.assertAlmostEqual(m["avg_tool_ms"], 1000.0)
            self.assertAlmostEqual(m["max_tool_ms"], 1500.0)
            # Внутри ходов: turn1 = 1.0 + 1.5 = 2.5s, turn2 = 1.0s; active = 8.0s.
            self.assertAlmostEqual(m["tool_time_in_turns_s"], 3.5)
            self.assertAlmostEqual(m["llm_gap_s"], 4.5)
            self.assertAlmostEqual(m["active_turn_s"], 8.0)
            # Per-agent разрез использует только записи Agent01 (agent mismatch отфильтрован).
            agent_m = m["agents"]["Agent01.log"]
            self.assertEqual(agent_m["tool_calls_source"], "trace")
            self.assertEqual(agent_m["tool_calls"], 4)
            self.assertAlmostEqual(agent_m["tool_time_s"], 4.0)
            self.assertAlmostEqual(agent_m["llm_gap_s"], 4.5)
            detail = m["turns_detail"]
            self.assertEqual(len(detail), 2)
            self.assertAlmostEqual(detail[0]["tool_time_s"], 2.5)
            self.assertAlmostEqual(detail[0]["llm_gap_s"], 2.5)
            self.assertEqual(detail[0]["tool_calls"], 2)
            self.assertAlmostEqual(detail[1]["tool_time_s"], 1.0)
            self.assertAlmostEqual(detail[1]["llm_gap_s"], 2.0)
            self.assertEqual(detail[1]["tool_calls"], 1)

            # Явный --trace к одному лог-файлу (single arm) и --json CLI.
            proc = subprocess.run(
                [sys.executable, str(Path(__file__).resolve()), str(log),
                 "--trace", str(trace), "--json"],
                capture_output=True, text=True, encoding="utf-8", timeout=20,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            data = json.loads(proc.stdout)
            self.assertEqual(set(data["arms"]), {"Agent01"})
            cli_m = data["arms"]["Agent01"]
            self.assertEqual(cli_m["tool_calls_source"], "trace")
            self.assertEqual(cli_m["tool_calls"], 5)
            self.assertAlmostEqual(cli_m["llm_gap_s"], 4.5)

    def test_trace_explicit_multi_arm_windows_and_unmatched(self) -> None:
        import tempfile
        with tempfile.TemporaryDirectory(prefix="ab-metrics-trace-arms-") as tmp:
            arm1 = Path(tmp) / "arm1"
            arm2 = Path(tmp) / "arm2"
            arm1.mkdir()
            arm2.mkdir()
            (arm1 / "Agent01.log").write_text("[10:00:05] Agent01 rc=0 5.0s\nok\n", encoding="utf-8")
            (arm2 / "Agent01.log").write_text("[11:00:05] Agent01 rc=0 5.0s\nok\n", encoding="utf-8")
            trace = Path(tmp) / "all-tools.jsonl"
            lines = [
                {"ts": _local_ts_ms(10, 0, 2), "tool": "find_block", "ms": 1000.0, "ok": True, "agent": "Agent01"},
                {"ts": _local_ts_ms(11, 0, 2), "tool": "break", "ms": 2000.0, "ok": True, "agent": "Agent01"},
                {"ts": _local_ts_ms(12, 0, 2), "tool": "give", "ms": 500.0, "ok": True, "agent": "Agent01"},
            ]
            trace.write_text("\n".join(json.dumps(line) for line in lines) + "\n", encoding="utf-8")
            report, _ordered = build_report([str(arm1), str(arm2)], trace_paths=[str(trace)], details=True)
            m1 = report["arms"]["arm1"]
            m2 = report["arms"]["arm2"]
            self.assertEqual(m1["tool_calls_source"], "trace")
            self.assertEqual(m1["tool_calls"], 1)
            self.assertEqual(m1["tool_counts"], {"find_block": 1})
            self.assertAlmostEqual(m1["tool_time_s"], 1.0)
            self.assertAlmostEqual(m1["tool_time_in_turns_s"], 1.0)
            self.assertAlmostEqual(m1["llm_gap_s"], 4.0)
            self.assertEqual(m2["tool_calls_source"], "trace")
            self.assertEqual(m2["tool_calls"], 1)
            self.assertEqual(m2["tool_counts"], {"break": 1})
            self.assertAlmostEqual(m2["tool_time_s"], 2.0)
            self.assertAlmostEqual(m2["tool_time_in_turns_s"], 2.0)
            self.assertAlmostEqual(m2["llm_gap_s"], 3.0)
            self.assertEqual(report["unmatched_trace_entries"], 1)


def _local_ts_ms(h: int, m: int, s: int, ms: int = 0) -> int:
    """Локальная метка времени (фиксированная дата) в unix ms для синтетических трасс."""
    base = time.mktime((2026, 1, 15, h, m, s, 0, 0, -1))
    return int(round(base * 1000.0)) + ms


if __name__ == "__main__":
    raise SystemExit(main())

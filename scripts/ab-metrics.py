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
    python scripts/ab-metrics.py <logfile|dir> [<logfile|dir> ...] [--json] [--details]
    python scripts/ab-metrics.py --self-test
"""
from __future__ import annotations

import argparse
import json
import re
import sys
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


def summarize_turns(turns: list[Turn], wall_span_s: float) -> dict[str, Any]:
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

    tools: dict[str, int] = {}
    for t in turns:
        for name, count in t.tool_counts.items():
            tools[name] = tools.get(name, 0) + count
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
        "tool_calls": sum(tools.values()),
        "tool_counts": dict(sorted(tools.items())),
        "logs_collected": sum(t.logs_collected for t in turns),
        "crafted_items": dict(sorted(crafted.items())),
        "tokens": tokens,
        "cost_usd": round(cost, 4) if cost is not None else None,
    }


def summarize_file(report: FileReport) -> dict[str, Any]:
    return summarize_turns(report.turns, report.wall_span_s)


def summarize_arm(reports: list[FileReport], details: bool = False) -> dict[str, Any]:
    all_turns: list[Turn] = []
    for report in reports:
        all_turns.extend(report.turns)
    wall = max((r.wall_span_s for r in reports), default=0.0)
    metrics = summarize_turns(all_turns, wall)
    out: dict[str, Any] = dict(metrics)
    out["files"] = len(reports)
    out["agents"] = {r.path.name: summarize_file(r) for r in reports}
    if details:
        out["turns_detail"] = [
            {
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
            for t in all_turns
        ]
    return out


def expand_inputs(paths: list[str]) -> list[tuple[str, list[Path]]]:
    arms: list[tuple[str, list[Path]]] = []
    used: dict[str, int] = {}
    for raw in paths:
        path = Path(raw)
        if path.is_dir():
            files = sorted(p for p in path.iterdir() if p.is_file() and p.suffix == ".log")
            if not files:
                files = sorted(p for p in path.rglob("*.log") if p.is_file())
            label = path.name or str(path)
        elif path.is_file():
            files = [path]
            label = path.stem
        else:
            raise FileNotFoundError(f"log path not found: {raw}")
        if not files:
            raise FileNotFoundError(f"no .log files under: {raw}")
        used[label] = used.get(label, 0) + 1
        if used[label] > 1:
            label = f"{label}-{used[label]}"
        arms.append((label, files))
    return arms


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
    print(f"  tool_calls (visible mcp__ markers): {summary['tool_calls']} {summary['tool_counts'] or ''}".rstrip())
    crafted = summary["crafted_items"]
    print(f"  collected: logs {summary['logs_collected']}"
          f"{', crafted ' + str(crafted) if crafted else ''}")
    cost = f"{summary['cost_usd']:.4f} USD" if summary["cost_usd"] is not None else "n/a"
    print(f"  tokens: {_fmt(summary['tokens'])}  cost: {cost}")
    print("  note: active_turn includes LLM+MCP; per-tool timestamps and usage are not in agent-loop logs")


def _print_table(arms: list[tuple[str, dict[str, Any]]]) -> None:
    headers = ["arm", "turns", "ok", "timeout", "err", "active_s", "avg_s", "max_s",
               "wall_s", "idle_s", "tools", "logs", "crafted", "tokens"]
    rows = []
    for name, m in arms:
        rows.append([
            name, str(m["turns"]), str(m["ok_turns"]), str(m["timeouts"]), str(m["errors"]),
            _fmt(m["active_turn_s"]), _fmt(m["avg_turn_s"]), _fmt(m["max_turn_s"]),
            _fmt(m["wall_span_s"]), _fmt(m["idle_gap_s"]), str(m["tool_calls"]),
            str(m["logs_collected"]), str(sum(m["crafted_items"].values())), _fmt(m["tokens"]),
        ])
    widths = [max(len(headers[i]), *(len(row[i]) for row in rows)) for i in range(len(headers))]
    print("  ".join(headers[i].ljust(widths[i]) for i in range(len(headers))))
    print("  ".join("-" * widths[i] for i in range(len(headers))))
    for row in rows:
        print("  ".join(row[i].ljust(widths[i]) for i in range(len(headers))))


def build_report(paths: list[str], details: bool = False) -> dict[str, Any]:
    arms_out: dict[str, Any] = {}
    ordered: list[tuple[str, dict[str, Any]]] = []
    for label, files in expand_inputs(paths):
        reports = [parse_log_file(p) for p in files]
        summary = summarize_arm(reports, details=details)
        arms_out[label] = summary
        ordered.append((label, summary))
    return {"arms": arms_out}, ordered


def main(argv: Optional[list[str]] = None) -> int:
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "replace")):
        try:
            stream.reconfigure(encoding="utf-8", errors=errors)  # type: ignore[attr-defined]
        except Exception:
            pass
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("logs", nargs="*", help="лог-файлы agent-loop или каталоги с *.log")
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
        report, ordered = build_report(args.logs, details=args.details)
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


if __name__ == "__main__":
    raise SystemExit(main())

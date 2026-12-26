#!/usr/bin/env python3
"""Метрики скорости агентов WarMinecraft (SPEED R&D): baseline-логи и turns.jsonl быстрого рантайма.

Примеры:
  py -3 local-runtime/speed-metrics.py --baseline-logs local-runtime/state/agent-logs
  py -3 local-runtime/speed-metrics.py --turns local-runtime/state/agent-logs/turns.jsonl --skips local-runtime/state/agent-logs
  py -3 local-runtime/speed-metrics.py --baseline-sessions local-runtime/state/pi-sessions --baseline-logs local-runtime/state/agent-logs
  py -3 local-runtime/speed-metrics.py --self-test
"""
from __future__ import annotations

import argparse
import json
import re
import statistics
import tempfile
from collections import Counter, defaultdict
from pathlib import Path

RC_RE = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\] (Agent\d+) rc=(-?\d+) ([0-9.]+)s")
SKIP_RE = re.compile(r"^\[(\d\d):(\d\d):(\d\d)\] (Agent\d+) SKIP (\S+)")


def pct(vals, q):
    if not vals:
        return None
    s = sorted(vals)
    i = min(len(s) - 1, max(0, int(round((len(s) - 1) * q))))
    return s[i]


def stats(vals, unit=""):
    vals = [v for v in vals if isinstance(v, (int, float))]
    if not vals:
        return {"n": 0}
    return {
        "n": len(vals), "median": round(statistics.median(vals), 2),
        "mean": round(statistics.mean(vals), 2), "p25": round(pct(vals, 0.25), 2),
        "p75": round(pct(vals, 0.75), 2), "p90": round(pct(vals, 0.9), 2),
        "min": round(min(vals), 2), "max": round(max(vals), 2), "unit": unit,
    }


def read_baseline_logs(logdir: Path) -> dict:
    turns = []
    skips = Counter()
    per_agent = defaultdict(list)
    for lp in sorted(logdir.glob("Agent*.log")):
        agent = lp.stem
        for line in lp.read_text(encoding="utf-8", errors="replace").splitlines():
            m = RC_RE.match(line)
            if m and m.group(5) == "0":
                dur = float(m.group(6))
                turns.append(dur)
                per_agent[agent].append(dur)
                continue
            ms = SKIP_RE.match(line)
            if ms:
                skips[ms.group(5)] += 1
    return {
        "log_turns": stats(turns, "s"),
        "per_agent_median_s": {a: round(statistics.median(v), 2) for a, v in sorted(per_agent.items()) if v},
        "fast_skips": dict(skips.most_common()),
    }


def read_sessions(sessdir: Path) -> dict:
    turns = []
    rounds = []
    tools = []
    tool_names = Counter()
    for agent_dir in sorted(sessdir.iterdir()):
        if not agent_dir.is_dir():
            continue
        for f in sorted(agent_dir.glob("*.jsonl")):
            try:
                events = [json.loads(l) for l in f.read_text(encoding="utf-8").splitlines() if l.strip()]
            except Exception:
                continue
            cur = None
            pending_calls = []
            for e in events:
                if e.get("type") != "message":
                    continue
                m = e.get("message", {})
                role = m.get("role")
                if role == "user":
                    if cur:
                        turns.append(cur)
                    cur = {"llm": 0.0, "tool": 0.0, "rounds": 0, "calls": 0, "start": e.get("timestamp"),
                           "end": e.get("timestamp"), "cache_last": 0}
                elif role == "assistant" and cur is not None:
                    dur = (m.get("durationMs") or 0) / 1000.0
                    cur["llm"] += dur
                    cur["rounds"] += 1
                    cur["end"] = e.get("timestamp")
                    usage = m.get("usage") or {}
                    if isinstance(usage.get("cacheRead"), int):
                        cur["cache_last"] = max(cur["cache_last"], usage["cacheRead"])
                    content = m.get("content") or []
                    if isinstance(content, list):
                        for c in content:
                            if isinstance(c, dict) and c.get("type") == "toolCall":
                                pending_calls.append(c.get("name") or "?")
                                cur["calls"] += 1
                elif role == "toolResult" and cur is not None:
                    dur = (m.get("durationMs") or 0) / 1000.0
                    cur["tool"] += dur
                    cur["end"] = e.get("timestamp")
                    rounds.append(dur)
                    if pending_calls:
                        name = (m.get("toolName") or pending_calls.pop(0) or "?").split("__")[-1]
                        tool_names[name] += 1
                        tools.append(dur)
            if cur:
                turns.append(cur)
    # оценка overhead: только если есть совпадение с логами, здесь — session-to-session длительности
    return {
        "session_turns": len(turns),
        "turns": stats([t["llm"] + t["tool"] for t in turns], "s"),
        "llm_round_sec": stats([r for t in turns for r in [t["llm"] / max(1, t["rounds"])]] if False else [], "s"),
        "llm_rounds_per_turn": stats([t["rounds"] for t in turns], ""),
        "calls_per_turn": stats([t["calls"] for t in turns], ""),
        "llm_sec_per_turn": stats([t["llm"] for t in turns], "s"),
        "tool_sec_per_turn": stats([t["tool"] for t in turns], "s"),
        "cache_read_last": stats([t["cache_last"] for t in turns], "tok"),
        "tool_calls_by_name": dict(tool_names.most_common()),
    }


def read_turns(metrics_file: Path) -> dict:
    rows = []
    if metrics_file.is_file():
        for line in metrics_file.read_text(encoding="utf-8", errors="replace").splitlines():
            if line.strip():
                try:
                    rows.append(json.loads(line))
                except Exception:
                    pass
    ok = [r for r in rows if r.get("rc") == 0]
    tool_calls = [c for r in ok for c in (r.get("tool_calls") or [])]
    by_name = Counter(c.get("name", "?") for c in tool_calls)
    phases = Counter(r.get("phase") for r in ok)
    return {
        "turns": len(ok),
        "timeouts_or_errors": len(rows) - len(ok),
        "wall_sec": stats([(r.get("wall_ms") or 0) / 1000.0 for r in ok], "s"),
        "llm_rounds": stats([r.get("llm_rounds") for r in ok], ""),
        "tools_per_turn": stats([r.get("tools_count") for r in ok], ""),
        "tool_ms": stats([c.get("ms") for c in tool_calls], "ms"),
        "prefetch_ms": stats([r.get("prefetch_ms") for r in ok], "ms"),
        "startup_ms": stats([r.get("startup_ms") for r in ok], "ms"),
        "abort_after_round_pct": round(100.0 * sum(1 for r in ok if r.get("aborted_after_round")) / len(ok), 1) if ok else None,
        "turns_without_tool_calls": sum(1 for r in ok if not (r.get("tool_calls") or [])),
        "phases": dict(phases),
        "tool_calls_by_name": dict(by_name.most_common()),
        "input_tokens_sum": sum(r.get("input_tokens") or 0 for r in ok),
        "cache_read_sum": sum(r.get("cache_read") or 0 for r in ok),
        "output_tokens_sum": sum(r.get("output_tokens") or 0 for r in ok),
    }


def run_self_test() -> int:
    errors = []
    with tempfile.TemporaryDirectory() as td:
        d = Path(td)
        (d / "Agent09.log").write_text(
            "[10:00:05] Agent09 rc=0 12.5s\nтекст\n[10:01:00] Agent09 SKIP client_connection (skips=1)\n"
            "[10:02:00] Agent09 rc=0 7.5s\n[10:03:00] Agent09 TIMEOUT 90s\n", encoding="utf-8")
        base = read_baseline_logs(d)
        if base["log_turns"]["n"] != 2 or abs(base["log_turns"]["median"] - 10.0) > 0.01:
            errors.append(f"baseline: {base}")
        if base["fast_skips"].get("client_connection") != 1:
            errors.append(f"skips: {base}")
        mf = d / "turns.jsonl"
        rows = [
            {"agent": "Agent09", "turn": 1, "phase": "peace", "rc": 0, "wall_ms": 2500, "llm_rounds": 1,
             "tools_count": 1, "aborted_after_round": True, "startup_ms": 1800, "prefetch_ms": 180,
             "tool_calls": [{"name": "macro_chop_tree", "ms": 400, "ok": True}], "input_tokens": 500, "cache_read": 1000},
            {"agent": "Agent10", "turn": 1, "phase": "peace", "rc": 0, "wall_ms": 1500, "llm_rounds": 1,
             "tools_count": 0, "aborted_after_round": False, "startup_ms": 1600, "prefetch_ms": 170,
             "tool_calls": []},
        ]
        mf.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        m = read_turns(mf)
        if m["turns"] != 2 or abs(m["wall_sec"]["median"] - 2.0) > 0.01 or m["turns_without_tool_calls"] != 1:
            errors.append(f"turns: {m}")
    if errors:
        for e in errors:
            print("self-test FAIL:", e)
        return 1
    print("speed-metrics self-test OK")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("--baseline-logs", help="каталог state/agent-logs (строки rc=... из agent-loop)")
    ap.add_argument("--baseline-sessions", help="каталог state/pi-sessions (разбор pi JSONL)")
    ap.add_argument("--turns", help="state/agent-logs/turns.jsonl быстрого рантайма")
    ap.add_argument("--skips", help="каталог логов для подсчёта SKIP (быстрый рантайм)")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--self-test", action="store_true")
    args = ap.parse_args()
    if args.self_test:
        return run_self_test()
    out = {}
    if args.baseline_logs:
        out["baseline_logs"] = read_baseline_logs(Path(args.baseline_logs))
    if args.baseline_sessions:
        out["baseline_sessions"] = read_sessions(Path(args.baseline_sessions))
    if args.turns:
        out["fast_turns"] = read_turns(Path(args.turns))
    if args.skips:
        out["fast_skips"] = read_baseline_logs(Path(args.skips)).get("fast_skips", {})
    if args.json:
        print(json.dumps(out, ensure_ascii=False, indent=2))
    else:
        for section, data in out.items():
            print(f"== {section} ==")
            for k, v in data.items():
                print(f"  {k}: {v}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

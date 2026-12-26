#!/usr/bin/env python3
"""Генератор видео- cues (side A) для контракта docs/horizon/VIDEO-CAMERA.md.

Читает логи мода/режиссёра и пишет `video/cues.jsonl` (по строке — один компактный
JSON, UTF-8, LF, flush после каждой строки). Watcher стороны B читает только этот файл.

Источники (CLI или env):
  --events     events.jsonl       AW_GAME_EVENTS_FILE  (по умолчанию <state>/events.jsonl)
  --referee    referee.jsonl      AW_REFEREE_FILE      (по умолчанию <state>/referee.jsonl)
  --status     agents-status.json AW_STATUS_FILE       (по умолчанию <state>/agents-status.json)
  --out        video/cues.jsonl   AW_CUES_FILE         (по умолчанию <state>/video/cues.jsonl)
  --bed-wolves x,y,z              AW_BED_WOLVES
  --bed-ravens x,y,z              AW_BED_RAVENS
  --interval   1.0                период опроса в tail-режиме, сек
  --once                          обработать текущие файлы и выйти
  --cursor-file PATH              offset/dedup state (по умолчанию <out>.cursor.json)

<state> = $AW_STATE_DIR, иначе $HOME/aw/state, иначе локальный ./state.
Cursor хранит offsets по абсолютным путям файлов, last_phase и last_winner.
Ротация/усечение: если размер файла меньше сохранённого offset — чтение с 0.
Malformed/non-JSON строки и неизвестные типы игнорируются; в cues попадают только
Agent01..Agent08 и названия племён (wolves/ravens); тексты обрезаются до 200 символов.

Cue: {"ts":<unix ms>,"kind":<kind>,"actor":<str|null>,"target":<str|null>,"text":<str>}
kinds: phase | pvp_kill | damage | bed_break | winner | respawn | rule_violation.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import signal
import sys
import threading
import time
import unittest
from pathlib import Path
from typing import Any, Optional

AGENT_TRIBES: dict[str, str] = {
    "Agent01": "wolves", "Agent02": "wolves", "Agent03": "wolves", "Agent04": "wolves",
    "Agent05": "ravens", "Agent06": "ravens", "Agent07": "ravens", "Agent08": "ravens",
}
PHASES = frozenset({"peace", "war", "ended"})
TEAMS = frozenset({"wolves", "ravens"})
MAX_TEXT = 200


def _clean_text(text: Any) -> str:
    value = str(text).strip()
    value = re.sub(r"\s+", " ", value)
    return value[:MAX_TEXT]


def _event_ts(value: Any) -> Optional[int]:
    if isinstance(value, (int, float)) and not isinstance(value, bool) and math.isfinite(float(value)):
        try:
            return int(value)
        except (ValueError, OverflowError):
            return None
    return None


def _agent_name(value: Any) -> Optional[str]:
    if isinstance(value, str):
        name = value.strip()
        if name in AGENT_TRIBES:
            return name
    return None


def _tribe(name: str) -> str:
    return AGENT_TRIBES[name]


def _parse_bed_spec(value: Any) -> Optional[tuple[int, int, int]]:
    if value is None:
        return None
    if isinstance(value, (list, tuple)) and len(value) == 3:
        if all(type(v) is int for v in value):
            return int(value[0]), int(value[1]), int(value[2])
        return None
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    parts = [p for p in re.split(r"[,\s]+", text) if p]
    if len(parts) != 3:
        return None
    try:
        return int(parts[0]), int(parts[1]), int(parts[2])
    except ValueError:
        return None


def _parse_pos(value: Any) -> Optional[tuple[int, int, int]]:
    if isinstance(value, (list, tuple)) and len(value) == 3:
        nums: list[int] = []
        for item in value:
            if isinstance(item, bool) or not isinstance(item, (int, float)):
                return None
            if isinstance(item, float) and not item.is_integer():
                return None
            nums.append(int(item))
        return nums[0], nums[1], nums[2]
    if isinstance(value, str):
        parts = [p for p in re.split(r"[,\s]+", value.strip().strip("[]")) if p]
        if len(parts) == 3:
            try:
                return int(parts[0]), int(parts[1]), int(parts[2])
            except ValueError:
                return None
    return None


def _is_bed_block(block: str) -> bool:
    lowered = block.strip().lower()
    return lowered == "minecraft:bed" or lowered.endswith("_bed")


def _on_bed(pos: tuple[int, int, int], bed: tuple[int, int, int]) -> bool:
    """Та же проверка, что в режиссёре: точная клетка или соседняя половина по x/z на том же y."""
    if pos == bed:
        return True
    if pos[1] != bed[1]:
        return False
    return ((abs(pos[0] - bed[0]) == 1 and pos[2] == bed[2])
            or (abs(pos[2] - bed[2]) == 1 and pos[0] == bed[0]))


def _default_state_dir() -> Path:
    state_env = os.environ.get("AW_STATE_DIR")
    if state_env:
        return Path(state_env)
    home = os.environ.get("HOME")
    if home:
        return Path(home) / "aw" / "state"
    return Path("state")


def _default_paths() -> dict[str, Path]:
    state_dir = _default_state_dir()
    return {
        "events": Path(os.environ.get("AW_GAME_EVENTS_FILE") or (state_dir / "events.jsonl")),
        "referee": Path(os.environ.get("AW_REFEREE_FILE") or (state_dir / "referee.jsonl")),
        "status": Path(os.environ.get("AW_STATUS_FILE") or (state_dir / "agents-status.json")),
        "out": Path(os.environ.get("AW_CUES_FILE") or (state_dir / "video" / "cues.jsonl")),
    }


class CuesWriter:
    def __init__(self, events_path: Path, referee_path: Path, status_path: Path, out_path: Path,
                 bed_wolves: Optional[tuple[int, int, int]] = None,
                 bed_ravens: Optional[tuple[int, int, int]] = None,
                 cursor_path: Optional[Path] = None):
        self.events_path = Path(events_path)
        self.referee_path = Path(referee_path)
        self.status_path = Path(status_path)
        self.out_path = Path(out_path)
        self.bed_wolves = bed_wolves
        self.bed_ravens = bed_ravens
        self.cursor_path = Path(cursor_path) if cursor_path is not None else Path(str(self.out_path) + ".cursor.json")
        self.state = self._load_cursor()
        self._out_fh: Optional[Any] = None
        self._warned: set[str] = set()

    # --- служебное ---
    def _warn(self, message: str) -> None:
        if message in self._warned:
            return
        self._warned.add(message)
        try:
            print(f"cues-writer: {message}", file=sys.stderr)
        except Exception:
            pass

    def _load_cursor(self) -> dict:
        state: dict[str, Any] = {"version": 1, "offsets": {}, "last_phase": None, "last_winner": None}
        if not self.cursor_path.is_file():
            return state
        try:
            obj = json.loads(self.cursor_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return state
        if not isinstance(obj, dict):
            return state
        raw_offsets = obj.get("offsets")
        if isinstance(raw_offsets, dict):
            for key, value in raw_offsets.items():
                if isinstance(key, str) and type(value) is int and value >= 0:
                    state["offsets"][key] = value
        last_phase = obj.get("last_phase")
        if isinstance(last_phase, str) and last_phase in PHASES:
            state["last_phase"] = last_phase
        last_winner = obj.get("last_winner")
        if isinstance(last_winner, str) and last_winner in TEAMS:
            state["last_winner"] = last_winner
        return state

    def _save_cursor(self) -> None:
        try:
            self.cursor_path.parent.mkdir(parents=True, exist_ok=True)
            tmp = self.cursor_path.with_name(self.cursor_path.name + ".tmp")
            with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(self.state, ensure_ascii=False, separators=(",", ":")) + "\n")
                fh.flush()
            os.replace(tmp, self.cursor_path)
        except OSError as exc:
            self._warn(f"cannot save cursor file {self.cursor_path}: {exc}")

    def _ensure_out(self) -> Optional[Any]:
        if self._out_fh is not None:
            return self._out_fh
        try:
            self.out_path.parent.mkdir(parents=True, exist_ok=True)
            self._out_fh = open(self.out_path, "a", encoding="utf-8", newline="\n")
        except OSError as exc:
            self._warn(f"cannot open cues file {self.out_path}: {exc}")
            return None
        return self._out_fh

    def _write_cue(self, cue: dict) -> bool:
        line = json.dumps(cue, ensure_ascii=False, separators=(",", ":")) + "\n"
        fh = self._ensure_out()
        if fh is None:
            return False
        try:
            fh.write(line)
            fh.flush()
            return True
        except OSError as exc:
            self._warn(f"cannot write cues file {self.out_path}: {exc}")
            try:
                fh.close()
            except Exception:
                pass
            self._out_fh = None
            return False

    def close(self) -> None:
        if self._out_fh is not None:
            try:
                self._out_fh.flush()
                self._out_fh.close()
            except Exception:
                pass
            self._out_fh = None

    @staticmethod
    def _make_cue(ts: int, kind: str, actor: Optional[str], target: Optional[str], text: str) -> dict:
        return {"ts": int(ts), "kind": kind, "actor": actor, "target": target, "text": _clean_text(text)}

    def _read_new_objects(self, path: Path, final: bool) -> list[dict]:
        """Дочитать новые строки JSON-объекты с сохранённого offset (rotation: size < offset → 0)."""
        key = str(path.resolve())
        offsets: dict[str, int] = self.state["offsets"]
        offset = offsets.get(key, 0)
        if type(offset) is not int or offset < 0:
            offset = 0
        if not path.exists():
            return []
        try:
            with open(path, "rb") as fh:
                size = os.fstat(fh.fileno()).st_size
                if size < offset:
                    offset = 0
                    offsets[key] = 0
                if size == offset:
                    return []
                fh.seek(offset)
                chunk = fh.read()
        except OSError as exc:
            self._warn(f"cannot read {path}: {exc}")
            return []
        objects: list[dict] = []
        pos = 0
        total = len(chunk)
        while pos < total:
            newline = chunk.find(b"\n", pos)
            if newline < 0:
                if not final:
                    break  # неполная строка в tail: offset остаётся на её начале
                raw = chunk[pos:]
                pos = total
            else:
                raw = chunk[pos:newline]
                pos = newline + 1
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except ValueError:
                continue  # malformed/non-JSON строки игнорируем
            if isinstance(obj, dict):
                objects.append(obj)
        offsets[key] = offset + pos
        return objects

    # --- маппинг событий мода ---
    def cue_from_event(self, ev: dict) -> Optional[dict]:
        if not isinstance(ev, dict):
            return None
        kind = ev.get("type")
        ts = _event_ts(ev.get("ts"))
        if ts is None or not isinstance(kind, str):
            return None
        data = ev.get("data") if isinstance(ev.get("data"), dict) else {}
        actor_raw = ev.get("actor")

        if kind == "death":
            victim = _agent_name(actor_raw)
            killer = _agent_name(data.get("killer"))
            if victim is None or killer is None:
                return None
            if _tribe(victim) == _tribe(killer):
                return None
            return self._make_cue(ts, "pvp_kill", killer, victim,
                                  f"PvP KILL {killer} → {victim}")

        if kind == "damage":
            attacker = _agent_name(actor_raw)
            victim = _agent_name(data.get("victim"))
            if attacker is None or victim is None or _tribe(attacker) == _tribe(victim):
                return None
            text = f"HIT {attacker} → {victim}"
            amount = data.get("amount")
            if isinstance(amount, (int, float)) and not isinstance(amount, bool) and math.isfinite(float(amount)):
                text += f" (-{max(0.0, float(amount)):.2f})"
            return self._make_cue(ts, "damage", attacker, victim, text)

        if kind == "respawn":
            actor = _agent_name(actor_raw)
            if actor is None:
                return None
            return self._make_cue(ts, "respawn", actor, None, f"respawn {actor}")

        if kind == "rule_violation":
            actor = _agent_name(actor_raw)
            rule = data.get("rule")
            if actor is None or not isinstance(rule, str) or not rule.strip():
                return None
            return self._make_cue(ts, "rule_violation", actor, None,
                                  f"rule_violation: {rule.strip()}")

        if kind == "block_break":
            actor = _agent_name(actor_raw)
            block = data.get("block")
            if actor is None or not isinstance(block, str) or not _is_bed_block(block):
                return None
            pos = _parse_pos(data.get("pos"))
            if pos is None:
                return None
            target: Optional[str] = None
            if self.bed_ravens is not None and _on_bed(pos, self.bed_ravens):
                target = "ravens"
            elif self.bed_wolves is not None and _on_bed(pos, self.bed_wolves):
                target = "wolves"
            if target is None:
                return None
            return self._make_cue(ts, "bed_break", actor, target, f"Bed broken: {target}")

        return None

    # --- маппинг referee/status ---
    def cue_from_phase_event(self, ev: dict) -> Optional[dict]:
        if not isinstance(ev, dict) or ev.get("type") != "phase":
            return None
        ts = _event_ts(ev.get("ts"))
        if ts is None:
            return None
        phase: Optional[str] = None
        for key in ("phase", "text"):
            value = ev.get(key)
            if isinstance(value, str):
                candidate = value.strip().lower()
                if candidate in PHASES:
                    phase = candidate
                    break
        if phase is None:
            return None
        if phase == self.state.get("last_phase"):
            return None
        self.state["last_phase"] = phase
        return self._make_cue(ts, "phase", None, None, phase)

    def cue_from_status(self) -> Optional[dict]:
        if not self.status_path.is_file():
            return None
        try:
            data = json.loads(self.status_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return None
        if not isinstance(data, dict):
            return None
        raw_winner = data.get("winner")
        if not isinstance(raw_winner, str):
            return None
        winner = raw_winner.strip().lower()
        if winner not in TEAMS:
            return None  # null/неизвестный winner (ничья — phase ended без winner) пропускаем
        if winner == self.state.get("last_winner"):
            return None
        ts = _event_ts(data.get("updatedAt"))
        if ts is None:
            ts = int(time.time() * 1000)
        self.state["last_winner"] = winner
        return self._make_cue(ts, "winner", None, winner, f"WINNER: {winner}")

    # --- цикл ---
    def process_once(self, final: bool = True) -> list[dict]:
        emitted: list[dict] = []

        for ev in self._read_new_objects(self.events_path, final=final):
            cue = self.cue_from_event(ev)
            if cue is not None and self._write_cue(cue):
                emitted.append(cue)

        for ev in self._read_new_objects(self.referee_path, final=final):
            old_phase = self.state.get("last_phase")
            cue = self.cue_from_phase_event(ev)
            if cue is not None:
                if self._write_cue(cue):
                    emitted.append(cue)
                else:
                    self.state["last_phase"] = old_phase  # не терять смену фазы при сбое записи

        old_winner = self.state.get("last_winner")
        cue = self.cue_from_status()
        if cue is not None:
            if self._write_cue(cue):
                emitted.append(cue)
            else:
                self.state["last_winner"] = old_winner

        self._save_cursor()
        return emitted


def run_writer(writer: CuesWriter, once: bool, interval: float,
               stop_event: Optional[threading.Event] = None) -> int:
    stop = stop_event or threading.Event()
    try:
        if once:
            writer.process_once(final=True)
            return 0
        while not stop.is_set():
            writer.process_once(final=False)
            if stop.wait(max(0.05, float(interval))):
                break
        writer._save_cursor()
        return 0
    finally:
        writer.close()


def _install_signal_handlers(stop: threading.Event) -> None:
    def handler(_signum, _frame) -> None:
        stop.set()

    for name in ("SIGINT", "SIGTERM", "SIGHUP"):
        sig = getattr(signal, name, None)
        if sig is None:
            continue
        try:
            signal.signal(sig, handler)
        except (ValueError, OSError):
            pass


def main(argv: Optional[list[str]] = None) -> int:
    for stream, errors in ((sys.stdout, "strict"), (sys.stderr, "replace")):
        try:
            stream.reconfigure(encoding="utf-8", errors=errors)  # type: ignore[attr-defined]
        except Exception:
            pass
    defaults = _default_paths()
    parser = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--events", default=str(defaults["events"]),
                        help="events.jsonl мода agentwar-core (env AW_GAME_EVENTS_FILE)")
    parser.add_argument("--referee", default=str(defaults["referee"]),
                        help="referee.jsonl режиссёра (env AW_REFEREE_FILE)")
    parser.add_argument("--status", default=str(defaults["status"]),
                        help="agents-status.json (env AW_STATUS_FILE)")
    parser.add_argument("--out", default=str(defaults["out"]),
                        help="выходной video/cues.jsonl (env AW_CUES_FILE)")
    parser.add_argument("--bed-wolves", default=os.environ.get("AW_BED_WOLVES"),
                        help="координаты кровати Волков x,y,z (env AW_BED_WOLVES)")
    parser.add_argument("--bed-ravens", default=os.environ.get("AW_BED_RAVENS"),
                        help="координаты кровати Ворон x,y,z (env AW_BED_RAVENS)")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="период опроса в tail-режиме, сек (default 1.0)")
    parser.add_argument("--once", action="store_true",
                        help="обработать текущие файлы и выйти")
    parser.add_argument("--cursor-file", default=None,
                        help="JSON cursor (по умолчанию <out>.cursor.json)")
    parser.add_argument("--self-test", action="store_true", help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.self_test:
        suite = unittest.TestLoader().loadTestsFromTestCase(CuesWriterTests)
        result = unittest.TextTestRunner(verbosity=2).run(suite)
        return 0 if result.wasSuccessful() else 1

    bed_wolves = _parse_bed_spec(args.bed_wolves)
    if args.bed_wolves and bed_wolves is None:
        print(f"cues-writer: ignoring invalid --bed-wolves {args.bed_wolves!r}", file=sys.stderr)
    bed_ravens = _parse_bed_spec(args.bed_ravens)
    if args.bed_ravens and bed_ravens is None:
        print(f"cues-writer: ignoring invalid --bed-ravens {args.bed_ravens!r}", file=sys.stderr)

    out_path = Path(args.out)
    cursor_path = Path(args.cursor_file) if args.cursor_file else None
    writer = CuesWriter(Path(args.events), Path(args.referee), Path(args.status), out_path,
                        bed_wolves=bed_wolves, bed_ravens=bed_ravens, cursor_path=cursor_path)
    stop = threading.Event()
    if not args.once:
        _install_signal_handlers(stop)
    try:
        return run_writer(writer, once=args.once, interval=args.interval, stop_event=stop)
    except KeyboardInterrupt:
        stop.set()
        writer._save_cursor()
        writer.close()
        return 0


# ---------------------------------------------------------------------------
# Self-tests (stdlib unittest, temp fixtures)
# ---------------------------------------------------------------------------

def _write_lines(path: Path, lines: list[Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w", encoding="utf-8", newline="\n") as fh:
        for item in lines:
            if isinstance(item, str):
                fh.write(item + "\n")
            else:
                fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")


def _append_lines(path: Path, lines: list[Any]) -> None:
    with open(path, "a", encoding="utf-8", newline="\n") as fh:
        for item in lines:
            if isinstance(item, str):
                fh.write(item + "\n")
            else:
                fh.write(json.dumps(item, ensure_ascii=False, separators=(",", ":")) + "\n")


def _read_cues(path: Path) -> list[dict]:
    if not path.is_file():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


class CuesWriterTests(unittest.TestCase):
    def setUp(self) -> None:
        import tempfile
        self._tmp = tempfile.TemporaryDirectory(prefix="cues-writer-test-")
        self.addCleanup(self._tmp.cleanup)
        self.tmp = Path(self._tmp.name)
        self.events = self.tmp / "events.jsonl"
        self.referee = self.tmp / "referee.jsonl"
        self.status = self.tmp / "agents-status.json"
        self.out = self.tmp / "video" / "cues.jsonl"

    def _writer(self, *, bed_wolves=(10, 64, 10), bed_ravens=(-10, 64, -10),
                cursor: Optional[Path] = None) -> CuesWriter:
        return CuesWriter(self.events, self.referee, self.status, self.out,
                          bed_wolves=bed_wolves, bed_ravens=bed_ravens, cursor_path=cursor)

    def _run_once(self, **kwargs) -> list[dict]:
        writer = self._writer(**kwargs)
        emitted = writer.process_once(final=True)
        writer.close()
        return emitted

    def test_pvp_kill_enemy_vs_friendly_and_mob_ignored(self) -> None:
        _write_lines(self.events, [
            {"ts": 1000, "type": "death", "actor": "Agent05", "data": {"cause": "player", "killer": "Agent01"}},
            # friendly fire (same tribe) — игнорируется
            {"ts": 1001, "type": "death", "actor": "Agent02", "data": {"killer": "Agent01"}},
            # смерть от моба/окружения — нет killer
            {"ts": 1002, "type": "death", "actor": "Agent03", "data": {"cause": "mob"}},
            # killer не AgentNN — игнорируется
            {"ts": 1003, "type": "death", "actor": "Agent05", "data": {"killer": "Owner"}},
            # не-AgentNN жертва — игнорируется
            {"ts": 1004, "type": "death", "actor": "Owner", "data": {"killer": "Agent01"}},
            {"ts": 1005, "type": "death", "actor": "Agent08", "data": {"killer": "Agent02"}},
        ])
        emitted = self._run_once()
        self.assertEqual(len(emitted), 2)
        self.assertEqual(emitted[0], {
            "ts": 1000, "kind": "pvp_kill", "actor": "Agent01", "target": "Agent05",
            "text": "PvP KILL Agent01 → Agent05"})
        self.assertEqual(emitted[1], {
            "ts": 1005, "kind": "pvp_kill", "actor": "Agent02", "target": "Agent08",
            "text": "PvP KILL Agent02 → Agent08"})

    def test_damage_mapping_amount_and_tribes(self) -> None:
        _write_lines(self.events, [
            {"ts": 2000, "type": "damage", "actor": "Agent05",
             "data": {"victim": "Agent01", "amount": 1.0, "cause": "minecraft:player_attack"}},
            {"ts": 2001, "type": "damage", "actor": "Agent02",
             "data": {"victim": "Agent06", "amount": 2.5}},
            # friendly (одинаковое племя) — игнорируется
            {"ts": 2002, "type": "damage", "actor": "Agent01", "data": {"victim": "Agent02", "amount": 3.0}},
            # нет amount — текст без суффикса
            {"ts": 2003, "type": "damage", "actor": "Agent03", "data": {"victim": "Agent07"}},
            # не-AgentNN — игнорируется
            {"ts": 2004, "type": "damage", "actor": "Owner", "data": {"victim": "Agent07", "amount": 1.0}},
        ])
        emitted = self._run_once()
        self.assertEqual([c["text"] for c in emitted], [
            "HIT Agent05 → Agent01 (-1.00)",
            "HIT Agent02 → Agent06 (-2.50)",
            "HIT Agent03 → Agent07",
        ])
        self.assertTrue(all(c["kind"] == "damage" and c["actor"].startswith("Agent") for c in emitted))
        self.assertEqual(emitted[0]["target"], "Agent01")
        self.assertEqual(emitted[0]["ts"], 2000)

    def test_respawn_and_rule_violation(self) -> None:
        _write_lines(self.events, [
            {"ts": 3000, "type": "respawn", "actor": "Agent02"},
            {"ts": 3001, "type": "rule_violation", "actor": "Agent07",
             "data": {"rule": "lava_limit", "limit": 8, "window_ms": 600000, "block": "minecraft:lava"}},
            {"ts": 3002, "type": "rule_violation", "actor": "Agent07",
             "data": {"rule": "banned_block", "block": "minecraft:tnt"}},
            # не-AgentNN / без rule — игнорируются
            {"ts": 3003, "type": "respawn", "actor": "Camera01"},
            {"ts": 3004, "type": "rule_violation", "actor": "Agent02", "data": {}},
            {"ts": 3005, "type": "rule_violation", "actor": "Owner", "data": {"rule": "lava_limit"}},
        ])
        emitted = self._run_once()
        self.assertEqual(emitted, [
            {"ts": 3000, "kind": "respawn", "actor": "Agent02", "target": None, "text": "respawn Agent02"},
            {"ts": 3001, "kind": "rule_violation", "actor": "Agent07", "target": None,
             "text": "rule_violation: lava_limit"},
            {"ts": 3002, "kind": "rule_violation", "actor": "Agent07", "target": None,
             "text": "rule_violation: banned_block"},
        ])

    def test_bed_break_both_halves_and_ignored(self) -> None:
        wolves_bed = (10, 64, 10)   # вторая половина: (10,64,11) или (11,64,10)
        ravens_bed = (-10, 64, -10)  # вторая половина: (-10,64,-9) или (-9,64,-10)
        _write_lines(self.events, [
            {"ts": 4000, "type": "block_break", "actor": "Agent01",
             "data": {"block": "minecraft:red_bed", "pos": [-10, 64, -10], "dim": "minecraft:overworld"}},
            {"ts": 4001, "type": "block_break", "actor": "Agent02",
             "data": {"block": "minecraft:blue_bed", "pos": [-9, 64, -10], "dim": "minecraft:overworld"}},
            {"ts": 4002, "type": "block_break", "actor": "Agent05",
             "data": {"block": "minecraft:white_bed", "pos": [10, 64, 10], "dim": "minecraft:overworld"}},
            {"ts": 4003, "type": "block_break", "actor": "Agent06",
             "data": {"block": "minecraft:bed", "pos": [10, 64, 11], "dim": "minecraft:overworld"}},
            # неверная позиция / не кровать / не агент / другой y — игнорируются
            {"ts": 4004, "type": "block_break", "actor": "Agent03",
             "data": {"block": "minecraft:red_bed", "pos": [11, 64, 11], "dim": "minecraft:overworld"}},
            {"ts": 4005, "type": "block_break", "actor": "Agent03",
             "data": {"block": "minecraft:red_bed", "pos": [10, 65, 10], "dim": "minecraft:overworld"}},
            {"ts": 4006, "type": "block_break", "actor": "Agent03",
             "data": {"block": "minecraft:stone", "pos": [10, 64, 10], "dim": "minecraft:overworld"}},
            {"ts": 4007, "type": "block_break", "actor": "Owner",
             "data": {"block": "minecraft:red_bed", "pos": [10, 64, 10], "dim": "minecraft:overworld"}},
            {"ts": 4008, "type": "block_break", "actor": "Agent04",
             "data": {"block": "minecraft:red_bed", "pos": "bad-pos", "dim": "minecraft:overworld"}},
        ])
        emitted = self._run_once(bed_wolves=wolves_bed, bed_ravens=ravens_bed)
        self.assertEqual(emitted, [
            {"ts": 4000, "kind": "bed_break", "actor": "Agent01", "target": "ravens", "text": "Bed broken: ravens"},
            {"ts": 4001, "kind": "bed_break", "actor": "Agent02", "target": "ravens", "text": "Bed broken: ravens"},
            {"ts": 4002, "kind": "bed_break", "actor": "Agent05", "target": "wolves", "text": "Bed broken: wolves"},
            {"ts": 4003, "kind": "bed_break", "actor": "Agent06", "target": "wolves", "text": "Bed broken: wolves"},
        ])
        # Без настроенных координат bed_break пропускается.
        self.out.unlink()
        self.events.unlink()
        _write_lines(self.events, [
            {"ts": 4010, "type": "block_break", "actor": "Agent01",
             "data": {"block": "minecraft:red_bed", "pos": [-10, 64, -10]}},
        ])
        self.assertEqual(self._run_once(bed_wolves=None, bed_ravens=None), [])
        self.assertFalse(self.out.exists())

    def test_phase_transitions_dedup_with_referee(self) -> None:
        _write_lines(self.referee, [
            {"ts": 5000, "phase": "peace", "type": "phase", "text": "peace"},
            {"ts": 5001, "phase": "peace", "type": "phase", "text": "peace"},
            {"ts": 5002, "phase": "war", "type": "phase", "text": "war"},
            {"ts": 5003, "phase": "war", "type": "phase", "text": "war"},
            {"ts": 5004, "phase": "ended", "type": "phase", "text": "ended"},
            {"ts": 5005, "type": "agent_status", "phase": "ended", "actor": "Agent01", "text": "playing"},
            {"ts": 5006, "phase": "unknown", "type": "phase", "text": "unknown"},
        ])
        emitted = self._run_once()
        self.assertEqual(emitted, [
            {"ts": 5000, "kind": "phase", "actor": None, "target": None, "text": "peace"},
            {"ts": 5002, "kind": "phase", "actor": None, "target": None, "text": "war"},
            {"ts": 5004, "kind": "phase", "actor": None, "target": None, "text": "ended"},
        ])
        # Повторный --once без изменений ничего не добавляет.
        self.assertEqual(self._run_once(), [])
        # Новая смена фазы (после ended снова war) эмитится.
        _append_lines(self.referee, [{"ts": 5007, "phase": "war", "type": "phase", "text": "war"}])
        emitted = self._run_once()
        self.assertEqual(emitted, [{"ts": 5007, "kind": "phase", "actor": None, "target": None, "text": "war"}])

    def test_winner_from_status_dedup_and_draw_skipped(self) -> None:
        self.events.touch()
        self.referee.touch()
        self.status.write_text(json.dumps({"updatedAt": 6000, "phase": "war", "winner": None}), encoding="utf-8")
        self.assertEqual(self._run_once(), [])

        self.status.write_text(json.dumps({"updatedAt": 6100, "phase": "ended", "winner": "wolves"}), encoding="utf-8")
        emitted = self._run_once()
        self.assertEqual(emitted, [{"ts": 6100, "kind": "winner", "actor": None, "target": "wolves",
                                    "text": "WINNER: wolves"}])
        # Тот же winner — без дубля.
        self.assertEqual(self._run_once(), [])
        # Другой winner — эмитится.
        self.status.write_text(json.dumps({"updatedAt": 6200, "phase": "ended", "winner": "ravens"}), encoding="utf-8")
        emitted = self._run_once()
        self.assertEqual(emitted, [{"ts": 6200, "kind": "winner", "actor": None, "target": "ravens",
                                    "text": "WINNER: ravens"}])
        # phase ended без winner (ничья) — winner не эмитится; невалидный winner тоже.
        self.status.write_text(json.dumps({"updatedAt": 6300, "phase": "ended", "winner": None}), encoding="utf-8")
        self.assertEqual(self._run_once(), [])
        self.status.write_text(json.dumps({"updatedAt": 6400, "phase": "ended", "winner": "draw"}), encoding="utf-8")
        self.assertEqual(self._run_once(), [])

    def test_cursor_resume_and_dedup_across_two_once_runs(self) -> None:
        import subprocess
        script = Path(__file__).resolve()
        _write_lines(self.events, [
            {"ts": 7000, "type": "death", "actor": "Agent05", "data": {"killer": "Agent01"}},
        ])
        _write_lines(self.referee, [
            {"ts": 7001, "phase": "war", "type": "phase", "text": "war"},
        ])
        self.status.write_text(json.dumps({"updatedAt": 7002, "phase": "ended", "winner": "wolves"}), encoding="utf-8")
        cmd = [sys.executable, str(script),
               "--events", str(self.events), "--referee", str(self.referee),
               "--status", str(self.status), "--out", str(self.out), "--once"]
        first = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(first.returncode, 0, first.stderr)
        cues = _read_cues(self.out)
        self.assertEqual([c["kind"] for c in cues], ["pvp_kill", "phase", "winner"])

        # Второй --once по тем же файлам: дублей нет, размер out не меняется.
        size_before = self.out.stat().st_size
        second = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(second.returncode, 0, second.stderr)
        self.assertEqual(self.out.stat().st_size, size_before)

        # Дописали новые события/фазу/статус — третий запуск берёт только новое.
        _append_lines(self.events, [
            {"ts": 7010, "type": "damage", "actor": "Agent06", "data": {"victim": "Agent02", "amount": 0.5}},
        ])
        _append_lines(self.referee, [
            {"ts": 7011, "phase": "ended", "type": "phase", "text": "ended"},
        ])
        self.status.write_text(json.dumps({"updatedAt": 7012, "phase": "ended", "winner": "ravens"}), encoding="utf-8")
        third = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", timeout=20)
        self.assertEqual(third.returncode, 0, third.stderr)
        cues = _read_cues(self.out)
        self.assertEqual([c["kind"] for c in cues],
                         ["pvp_kill", "phase", "winner", "damage", "phase", "winner"])
        self.assertEqual(cues[3]["text"], "HIT Agent06 → Agent02 (-0.50)")
        self.assertEqual(cues[4]["text"], "ended")
        self.assertEqual(cues[5]["target"], "ravens")
        cursor = json.loads(Path(str(self.out) + ".cursor.json").read_text(encoding="utf-8"))
        self.assertEqual(cursor["last_phase"], "ended")
        self.assertEqual(cursor["last_winner"], "ravens")
        self.assertTrue(all(v >= 0 for v in cursor["offsets"].values()))
        self.assertIn(str(self.events.resolve()), cursor["offsets"])

    def test_truncated_file_resets_offsets(self) -> None:
        _write_lines(self.events, [
            {"ts": 8000, "type": "respawn", "actor": "Agent01"},
            {"ts": 8001, "type": "respawn", "actor": "Agent02"},
        ])
        emitted = self._run_once()
        self.assertEqual(len(emitted), 2)
        cursor_path = Path(str(self.out) + ".cursor.json")
        old_offset = json.loads(cursor_path.read_text(encoding="utf-8"))["offsets"][str(self.events.resolve())]
        self.assertGreater(old_offset, 0)

        # Файл усечён/ротирован в меньший размер: offset > new size → читаем с 0.
        _write_lines(self.events, [
            {"ts": 8100, "type": "respawn", "actor": "Agent08"},
        ])
        self.assertLess(self.events.stat().st_size, old_offset)
        emitted = self._run_once()
        self.assertEqual(emitted, [{"ts": 8100, "kind": "respawn", "actor": "Agent08",
                                    "target": None, "text": "respawn Agent08"}])
        new_offset = json.loads(cursor_path.read_text(encoding="utf-8"))["offsets"][str(self.events.resolve())]
        self.assertEqual(new_offset, self.events.stat().st_size)
        self.assertEqual(self._run_once(), [])

    def test_malformed_unknown_and_text_limit_format(self) -> None:
        long_rule = "x" * 260
        raw_lines = [
            "{not json",
            "",
            "[1,2,3]",
            json.dumps({"ts": 9000, "type": "unknown_kind", "actor": "Agent01"}),
            json.dumps({"ts": "bad-ts", "type": "respawn", "actor": "Agent01"}),
            json.dumps({"ts": 9001, "type": "rule_violation", "actor": "Agent03",
                        "data": {"rule": long_rule}}),
        ]
        _write_lines(self.events, raw_lines)
        emitted = self._run_once()
        self.assertEqual(len(emitted), 1)
        cue = emitted[0]
        self.assertEqual(list(cue.keys()), ["ts", "kind", "actor", "target", "text"])
        self.assertEqual(cue["kind"], "rule_violation")
        self.assertEqual(len(cue["text"]), 200)
        self.assertTrue(cue["text"].startswith("rule_violation: xxx"))
        # Формат файла: UTF-8, ensure_ascii=False (стрелка не \u-escaped), компактные разделители, LF.
        raw = self.out.read_text(encoding="utf-8")
        self.assertTrue(raw.endswith("\n"))
        self.assertIn('"kind":"rule_violation"', raw)
        self.assertNotIn("\\u2192", raw)

        # Проверка юникода/компактности на pvp_kill.
        self.out.unlink()
        self.events.unlink()
        _write_lines(self.events, [
            {"ts": 9100, "type": "death", "actor": "Agent05", "data": {"killer": "Agent01"}},
        ])
        self._run_once()
        raw = self.out.read_text(encoding="utf-8")
        self.assertIn("PvP KILL Agent01 → Agent05", raw)
        self.assertNotIn("\\u2192", raw)
        self.assertFalse(raw.isascii())
        self.assertEqual(list(json.loads(raw).keys()), ["ts", "kind", "actor", "target", "text"])

    def test_cli_env_defaults_missing_files_and_bed_env(self) -> None:
        import subprocess
        script = Path(__file__).resolve()
        state = self.tmp / "state"
        env = dict(os.environ)
        env.update({
            "AW_GAME_EVENTS_FILE": str(state / "events.jsonl"),
            "AW_REFEREE_FILE": str(state / "referee.jsonl"),
            "AW_STATUS_FILE": str(state / "agents-status.json"),
            "AW_CUES_FILE": str(state / "video" / "cues.jsonl"),
            "AW_BED_WOLVES": "10,64,10",
            "AW_BED_RAVENS": "-10 64 -10",
            "PYTHONIOENCODING": "utf-8",
        })
        # Все файлы отсутствуют: --once не падает, out не создаётся.
        proc = subprocess.run([sys.executable, str(script), "--once"], capture_output=True,
                              text=True, encoding="utf-8", env=env, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        self.assertFalse((state / "video" / "cues.jsonl").exists())

        _write_lines(state / "events.jsonl", [
            {"ts": 10000, "type": "block_break", "actor": "Agent04",
             "data": {"block": "minecraft:red_bed", "pos": [-10, 64, -9]}},
        ])
        proc = subprocess.run([sys.executable, str(script), "--once"], capture_output=True,
                              text=True, encoding="utf-8", env=env, timeout=20)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        cues = _read_cues(state / "video" / "cues.jsonl")
        self.assertEqual(len(cues), 1)
        self.assertEqual(cues[0]["kind"], "bed_break")
        self.assertEqual(cues[0]["target"], "ravens")
        self.assertEqual(cues[0]["text"], "Bed broken: ravens")
        # Cursor по умолчанию лежит рядом с out.
        self.assertTrue((state / "video" / "cues.jsonl.cursor.json").is_file())


if __name__ == "__main__":
    raise SystemExit(main())

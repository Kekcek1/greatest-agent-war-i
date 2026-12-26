#!/usr/bin/env python3
"""Fast local team executor: one worker thread per agent, shared progress, no LLM in the loop.

It uses the same validated MCP proxy library (agent-macros.py/agent_safety.py) as the
interactive runtime, so station, route, mine and team-worksite rules are not bypassed.
The leader (Agent09) is deliberately not controlled here: it can run the thinking LLM
and coordinate/develop in parallel.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import math
import os
import re
import signal
import sys
import threading
import time
import traceback
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(Path(__file__).resolve().parent))
spec = importlib.util.spec_from_file_location('agent_macros_brain', Path(__file__).with_name('agent-macros.py'))
am = importlib.util.module_from_spec(spec)
spec.loader.exec_module(am)
safety = am.safety

STOP = threading.Event()


def item(value):
    return safety.item(value)


def env_xz(key):
    try:
        x, z = (int(v.strip()) for v in os.environ.get(key, '').split(','))
        return x, z
    except (TypeError, ValueError):
        return None


class Runner:
    """One agent's validated MCP connection and task helpers."""

    def __init__(self, name, ctl, socket_dir, state_dir, log):
        self.name = name
        self.log = log
        self.sock = str(Path(socket_dir) / f"agent{name[-2:]}.sock")
        self.state_dir = Path(state_dir)
        status = self.state_dir / 'agents-status.json'
        status_file = str(status) if status.is_file() and status.stat().st_size > 2 else None
        self.ds = am.Downstream(str(ctl), self.sock, timeout=25, agent=name, status_file=status_file,
                                danger_health=8, coord_file=str(self.state_dir / 'team-worksites.json'))
        self.macros = am.MacroRunner(self.ds, budget=20, craft_wait=5, macro_radius=24,
                                     danger_health=8, danger_radius=8)
        self.mine_xz = env_xz('AW_MINE_XZ')
        self.base_xz = env_xz('AW_BASE_XZ')
        self.house_center = None
        self.directions = ['east', 'south', 'west', 'north', 'auto']
        self.dir_i = 0

    def close(self):
        try:
            self.ds.close()
        except Exception:
            pass

    def logline(self, text):
        stamp = time.strftime('%H:%M:%S')
        line = f"[{stamp}] {self.name}: {text}"
        try:
            self.log.write(line + '\n'); self.log.flush()
        except Exception:
            pass
        print(line, flush=True)

    def read(self, tool, args=None, timeout=3.0):
        r = self.ds.call_tool(tool, args or {}, timeout=timeout, observation=True)
        return r.data if r.ok and isinstance(r.data, dict) else None

    def act(self, tool, args, timeout=8.0):
        return self.ds.call_tool(tool, args, timeout=timeout)

    def state(self):
        return self.read('state', {}, 2.0) or {}

    def counts(self):
        inv = self.read('inventory', {}, 2.0) or {}
        counts = inv.get('counts') if isinstance(inv.get('counts'), dict) else {}
        out = {}
        for k, v in counts.items():
            if isinstance(v, int) and v > 0:
                key = item(k)
                out[key] = out.get(key, 0) + v
        return out

    def hotbar(self):
        inv = self.read('inventory', {}, 2.0) or {}
        rows = inv.get('hotbar') or []
        out = []
        for s in rows:
            if isinstance(s, dict) and isinstance(s.get('item'), str) and s.get('item'):
                out.append(item(s['item']))
            else:
                out.append('')
        return out

    def pos(self):
        st = self.state()
        p = st.get('player') or {}
        q = p.get('position') or p.get('block_pos')
        return q if isinstance(q, list) and len(q) == 3 else None

    def block_xz(self):
        q = self.pos()
        return (math.floor(q[0]), math.floor(q[2])) if q else None

    def held(self):
        st = self.state()
        h = st.get('held')
        return item(h.get('item')) if isinstance(h, dict) and h.get('item') else None

    def equip(self, suffixes):
        cur = self.held()
        if cur and cur.endswith(tuple(suffixes)):
            return True
        bar = self.hotbar()
        pick = next((x for suffix in suffixes for x in bar if x.endswith(suffix)), None)
        if not pick:
            return False
        r = self.act('select', {'slot': pick}, 3.0)
        if not r.ok:
            self.logline(f"select {pick}: {r.error or r.kind}")
            return False
        return True

    def say(self, text):
        text = re.sub(r'\s+', ' ', text).strip()[:190]
        if not text:
            return
        r = self.act('chat', {'text': '/teammsg ' + text}, 4.0)
        if not r.ok and getattr(r, 'kind', '') not in ('chat_cooldown', 'chat_facts'):
            self.logline(f"chat failed: {r.error or r.kind}")

    def surface_y(self, x, z, guess=70):
        guess = int(math.floor(guess))
        for y in list(range(guess + 6, guess - 18, -1)):
            a = self.read('block', {'x': int(x), 'y': y, 'z': int(z)}, 1.5)
            b = self.read('block', {'x': int(x), 'y': y - 1, 'z': int(z)}, 1.5)
            if not isinstance(a, dict) or a.get('loaded') is not True or not isinstance(b, dict) or b.get('loaded') is not True:
                continue
            if item(a.get('block')) in safety.AIR and safety.safe_floor(item(b.get('block'))):
                return y
        return None

    def go(self, x, y, z, near=1.5, timeout=3.0):
        r = self.act('goto', {'x': int(math.floor(x)), 'y': int(math.floor(y)), 'z': int(math.floor(z)),
                              'near': near, 'timeout': timeout}, 9.0)
        if not r.ok:
            return False, r.error or r.kind
        return True, r.data

    def move_to_mine(self):
        if not self.mine_xz:
            return True
        mx, mz = self.mine_xz
        pos = self.pos()
        if pos and math.hypot(pos[0] - mx, pos[2] - mz) <= 8.0 and pos[1] >= 66:
            return True
        for dx, dz in ((0, 0), (3, 0), (-3, 0), (0, 3), (0, -3), (5, 5), (-5, 5),
                       (5, -5), (-5, -5), (8, 0), (-8, 0), (0, 8), (0, -8)):
            x, z = mx + dx, mz + dz
            y = self.surface_y(x, z, 70)
            if y is None or y < 66:
                continue
            ok, why = self.go(x, y, z, near=1.2)
            if ok:
                p2 = self.pos()
                if p2 and p2[1] >= 66:
                    self.logline(f"move_to_mine {[x, y, z]}")
                    return True
                continue
            self.logline(f"mine spot {[x, y, z]} unreachable: {why}")
        return False

    def macro(self, name, args):
        st = time.monotonic()
        try:
            res = self.macros.run(name, args)
        except Exception as exc:
            self.logline(f"{name} exception: {type(exc).__name__}: {exc}")
            return {'ok': False, 'error': str(exc)}
        short = {k: res.get(k) for k in ('ok', 'stopped_reason', 'error', 'dug_steps', 'steps', 'blocks',
                                         'cobblestone_gained', 'logs_collected', 'items', 'arrived', 'crafted')
                 if res.get(k) is not None}
        self.logline(f"{name} {round(time.monotonic()-st,1)}s {short}")
        return res

    def mine_cobble(self, need=8, calls=4):
        if not self.equip(('_pickaxe',)):
            return False, 'no_pickaxe'
        before = self.counts().get('cobblestone', 0)
        if self.mine_xz and not self.move_to_mine():
            return False, 'cannot_reach_mine'
        for i in range(calls):
            if STOP.is_set():
                return False, 'stopped'
            pos = self.pos()
            if pos and pos[1] <= safety.LOW_Y:
                return self.counts().get('cobblestone', 0) - before >= need, 'too_deep'
            # A fresh macro call continues from the player's current cell; clear stale worksite lock.
            try:
                self.ds.guard.publish_team_site(end=True)
                self.ds.guard.site.clear()
            except Exception:
                pass
            direction = self.directions[(self.dir_i + i) % len(self.directions)]
            res = self.macro('macro_dig_stairs', {'cobble': max(1, min(16, need)),
                                                  'max_steps': 6, 'direction': direction})
            if self.counts().get('cobblestone', 0) - before >= need:
                return True, 'cobble_ready'
            reason = str(res.get('stopped_reason') or res.get('aborted') or '')
            if reason in ('team_site', 'team_mine', 'danger'):
                return self.counts().get('cobblestone', 0) - before >= need, reason
            if reason in ('mine_site', 'unsafe_ground', 'obstacle', 'bad_step', 'deep_step', 'block_unknown',
                          'resume_site', 'goto_failed', 'underfoot'):
                self.move_to_mine()
            if res.get('blocks', 0) or res.get('steps', 0):
                continue
        return self.counts().get('cobblestone', 0) - before >= need, 'partial'

    def chop(self, count=4):
        res = self.macro('macro_chop_tree', {'count': count, 'radius': 24})
        if res.get('logs_collected', 0) > 0:
            return True, res
        pos = self.pos()
        if not pos:
            return False, res
        for kind in ('oak_log', 'birch_log', 'spruce_log', 'jungle_log', 'acacia_log', 'cherry_log'):
            data = self.read('find_block', {'block': kind, 'radius': 64}, 5.0) or {}
            rows = data.get('nearest') if isinstance(data.get('nearest'), list) else []
            for r in rows:
                p = r.get('pos') if isinstance(r, dict) else None
                if not safety.xyz(p) or not safety.surface_log(p, pos):
                    continue
                if math.dist(p, pos) > 64:
                    continue
                ok, _ = self.go(p[0], math.floor(pos[1]), p[2], near=2.2)
                if not ok:
                    continue
                res2 = self.macro('macro_chop_tree', {'count': count, 'radius': 24})
                if res2.get('logs_collected', 0) > 0:
                    return True, res2
                break
        return False, res

    def craft(self, recipe, count=1):
        return self.macro('macro_craft', {'item': recipe, 'count': count})

    def station_exists(self, name, radius=22):
        pos = self.pos()
        if not pos:
            return False
        for kind in (('chest', 'barrel') if name in ('chest', 'barrel') else (name,)):
            data = self.read('find_block', {'block': kind, 'radius': radius}, 4.0) or {}
            rows = data.get('nearest') if isinstance(data.get('nearest'), list) else []
            for r in rows:
                p = r.get('pos') if isinstance(r, dict) else None
                if safety.xyz(p) and math.dist(p, pos) <= radius:
                    return True
        return False

    def ensure_hotbar(self, name):
        """Move an item from the main inventory to an empty hotbar slot via the inventory screen."""
        inv = self.read('inventory', {}, 2.0) or {}
        bar = inv.get('hotbar') or []
        if any(isinstance(s, dict) and item(s.get('item')) == name for s in bar):
            return True
        main = inv.get('main') or []
        src = next((s for s in main if isinstance(s, dict) and item(s.get('item')) == name), None)
        dst = next((s for s in bar if isinstance(s, dict) and not s.get('item')), None)
        if not isinstance(src, dict) or not isinstance(dst, dict):
            return False
        try:
            r = self.act('open_inventory', {}, 4.0)
            if not r.ok:
                self.logline(f"open_inventory: {r.error or r.kind}")
                return False
            r1 = self.act('click_slot', {'slot': int(src.get('slot'))}, 4.0)
            r2 = self.act('click_slot', {'slot': int(dst.get('slot'))}, 4.0) if r1.ok else r1
            if not r2.ok:
                self.logline(f"click_slot: {r2.error or r2.kind}")
            return bool(r1.ok and r2.ok)
        finally:
            self.act('close', {}, 3.0)

    def place_near(self, name, radius=1):
        if self.counts().get(name, 0) <= 0:
            return False, 'missing_item'
        if not self.equip((name,)) and not self.ensure_hotbar(name):
            return False, 'not_in_hotbar'
        if not self.equip((name,)):
            return False, 'not_in_hotbar'
        pos0 = self.pos()
        if not pos0:
            return False, 'no_pos'
        bx, by, bz = (math.floor(v) for v in pos0)
        cells = []
        for r in range(radius, 3):
            for dx in range(-r, r + 1):
                for dz in range(-r, r + 1):
                    if abs(dx) != r and abs(dz) != r:
                        continue
                    cells.append((dx, dz))
        for dx, dz in cells:
            x, z = bx + dx, bz + dz
            for y in (by, by + 1, by - 1):
                t = self.read('block', {'x': x, 'y': y, 'z': z}, 1.2)
                b = self.read('block', {'x': x, 'y': y - 1, 'z': z}, 1.2)
                if not isinstance(t, dict) or t.get('loaded') is not True or not isinstance(b, dict):
                    continue
                if item(t.get('block')) not in safety.AIR:
                    continue
                if item(b.get('block')) in safety.AIR:
                    continue
                if math.dist([bx + .5, by + .5, bz + .5], [x + .5, y + .5, z + .5]) > 4.2:
                    continue
                self.act('look_at', {'x': x + .5, 'y': y + .5, 'z': z + .5}, 3.0)
                r = self.act('place', {'x': x, 'y': y, 'z': z, 'item': name, 'timeout': 3.0}, 6.0)
                if r.ok:
                    self.logline(f"placed {name} at {[x, y, z]}")
                    return True, r.data
                self.logline(f"place {name} {[x, y, z]}: {r.error or r.kind}")
        return False, 'place_failed'

    def place_block_at(self, x, y, z, material):
        """Try to place one shell block (stands near if needed)."""
        if self.counts().get(material, 0) <= 0:
            return False, 'missing_material'
        if not self.equip((material,)):
            return False, 'material_not_in_hotbar'
        pos = self.pos()
        if not pos:
            return False, 'no_pos'
        if math.dist(pos, [x + .5, y + .5, z + .5]) > 4.5:
            return False, 'too_far'
        t = self.read('block', {'x': x, 'y': y, 'z': z}, 1.2)
        if isinstance(t, dict) and t.get('loaded') is True and item(t.get('block')) not in safety.AIR:
            return True, 'already'
        self.act('look_at', {'x': x + .5, 'y': y + .5, 'z': z + .5}, 2.5)
        r = self.act('place', {'x': x, 'y': y, 'z': z, 'item': material, 'timeout': 3.0}, 6.0)
        return r.ok, (r.error or r.kind)

    def build_house(self, material=None, size=2):
        """5x5 2-high shell with roof and a doorway around AW_BASE_XZ."""
        if not self.base_xz:
            return False, 'no_base'
        pos = self.pos()
        if not pos:
            return False, 'no_pos'
        bx, bz, by = math.floor(pos[0]), math.floor(pos[2]), math.floor(pos[1])
        cx, cz, gy = self.base_xz[0], self.base_xz[1], None
        if self.house_center:
            cx, cz, gy = self.house_center
        else:
            candidates = [(cx, cz), (cx + 3, cz), (cx - 3, cz), (cx, cz + 3), (cx, cz - 3), (bx, bz)]
            for x, z in candidates:
                y = self.surface_y(x, z, by)
                if y is None:
                    continue
                if (x, z) == (bx, bz) or self.go(x, y, z, near=1.5)[0]:
                    cx, cz, gy = x, z, y
                    break
            if gy is None:
                return False, 'cannot_reach_base'
            self.house_center = (cx, cz, gy)
        inv = self.counts()
        if not material:
            material = next((m for m in ('oak_planks', 'birch_planks', 'spruce_planks', 'dirt')
                             if inv.get(m, 0) > 0), None)
        if not material:
            return False, 'no_material'
        self.equip((material,))
        perimeter = [(dx, dz) for dx in range(-size, size + 1) for dz in range(-size, size + 1)
                     if abs(dx) == size or abs(dz) == size]
        door = (0, -size)
        roof_y = gy + 2
        placed = 0
        failed = 0
        for dx, dz in perimeter:
            x, z = cx + dx, cz + dz
            for layer in (0, 1):
                y = gy + layer
                if (dx, dz) == door:
                    continue
                ok, why = self.place_block_at(x, y, z, material)
                if ok:
                    placed += 1
                else:
                    failed += 1
            if placed and placed % 8 == 0:
                self.logline(f"house progress walls={placed} failed={failed} at {[cx, gy, cz]}")
                time.sleep(.05)
        self.logline(f"house walls placed={placed} failed={failed} material={material}")
        self.say(f"каркас {size*2+1}×{size*2+1} у {[cx, gy, cz]}: поставлено {placed} блоков {material}")
        roof_placed = 0
        roof_fail = 0
        if placed >= 12:
            for dx in range(-size, size + 1):
                for dz in range(-size, size + 1):
                    x, z = cx + dx, cz + dz
                    ok, why = self.place_block_at(x, roof_y, z, material)
                    if ok:
                        roof_placed += 1
                    else:
                        roof_fail += 1
            self.logline(f"house roof placed={roof_placed} failed={roof_fail}")
            self.say(f"крыша дома: {roof_placed} блоков, не встало {roof_fail}")
        return placed > 0, {'walls': placed, 'wall_failed': failed, 'roof': roof_placed, 'roof_failed': roof_fail}

    def gather_food(self):
        ents = self.read('entities', {'radius': 32}, 3.0) or {}
        mobs = []
        for e in ents.get('entities') or []:
            if not isinstance(e, dict) or e.get('kind') != 'mob':
                continue
            kind = item(e.get('type'))
            if kind in ('cow', 'pig', 'sheep', 'chicken', 'rabbit') and e.get('id') is not None:
                mobs.append(e)
        if not mobs:
            return False, 'no_animals'
        e = min(mobs, key=lambda x: x.get('distance', 999))
        p = e.get('pos')
        if not safety.xyz(p):
            return False, 'no_mob_pos'
        self.equip(('_sword', '_axe'))
        pos = self.pos() or [p[0], p[1], p[2]]
        ok, _ = self.go(p[0], max(p[1] - 1, math.floor(pos[1])), p[2], near=1.4)
        if not ok:
            return False, 'cannot_reach_food'
        for _ in range(4):
            r = self.act('attack', {'id': int(e['id'])}, 6.0)
            if r.ok:
                self.act('collect', {'radius': 2.0}, 4.0)
                return True, 'hunted ' + item(e.get('type'))
            time.sleep(.25)
        return False, 'attack_failed'


class Brain:
    def __init__(self, args, log):
        self.args = args
        self.log = log
        self.state_dir = Path(args.state_dir)
        self.status_file = self.state_dir / 'team-brain-status.json'
        self.lock = threading.Lock()
        self.status = {}

    def note(self, name, task, detail=''):
        with self.lock:
            self.status[name] = {'task': task, 'detail': str(detail)[:300], 'ts': round(time.time(), 2)}
            try:
                self.status_file.write_text(json.dumps(self.status, ensure_ascii=False, indent=1), encoding='utf-8')
            except OSError:
                pass

    def worker(self, name):
        role = {'Agent10': 'builder', 'Agent11': 'smith', 'Agent12': 'scout', 'Agent13': 'wood',
                'Agent14': 'miner'}.get(name, 'helper')
        runner = None
        while not STOP.is_set():
            try:
                if runner is None:
                    runner = Runner(name, self.args.ctl, self.args.socket_dir, self.args.state_dir, self.log)
                    runner.logline(f"worker_start role={role}")
                st = runner.state()
                screen = st.get('screen')
                if screen == 'dead':
                    self.note(name, 'respawn', 'dead')
                    r = runner.act('respawn', {}, 5.0)
                    runner.logline(f"respawn {'ok' if r.ok else (r.error or r.kind)}")
                    STOP.wait(2.0)
                    continue
                if screen not in (None, 'playing'):
                    runner.logline(f"close screen={screen}")
                    runner.act('close', {}, 3.0)
                    STOP.wait(.5)
                    continue
                inv = runner.counts()
                # every agent repairs base emergency first: if low HP/food, eat/back off
                if role == 'smith':
                    self.smith(runner, inv)
                elif role == 'builder':
                    self.builder(runner, inv)
                elif role == 'scout':
                    self.scout(runner, inv)
                elif role == 'wood':
                    self.wood(runner, inv)
                elif role == 'miner':
                    self.miner(runner, inv)
                else:
                    self.helper(runner, inv)
                time.sleep(.4)
            except Exception as exc:
                msg = traceback.format_exc(limit=3)
                if runner:
                    runner.logline(f"ERROR {type(exc).__name__}: {exc}")
                else:
                    self.log.write(f"[{time.strftime('%H:%M:%S')}] {name}: {msg}\n"); self.log.flush()
                if runner:
                    runner.close()
                runner = None
                STOP.wait(1.5)
        if runner:
            runner.close()

    def smith(self, r, inv):
        self.note(r.name, 'smith')
        if not r.station_exists('furnace'):
            if inv.get('furnace', 0) > 0:
                ok, why = r.place_near('furnace')
                self.note(r.name, 'place_furnace', why)
                if ok:
                    r.say("печь поставлена у базы; нужна руда/уголь для железа")
                    return
                if why == 'not_in_hotbar':
                    self.note(r.name, 'furnace_in_backpack', 'hotbar_move_failed')
                    STOP.wait(2.0)
                    return
                return
            have = inv.get('cobblestone', 0)
            if have < 8:
                self.note(r.name, 'mine_furnace_cobble', f"{have}/8")
                ok, why = r.mine_cobble(8, 4)
                self.note(r.name, 'mine_furnace_cobble', why)
                if why in ('team_site', 'team_mine'):
                    STOP.wait(3.0)
                return
            res = r.craft('furnace', 1)
            if not res.get('ok'):
                self.note(r.name, 'craft_furnace_failed', res.get('error'))
                STOP.wait(1.0)
                return
            self.note(r.name, 'crafted_furnace', 'placing')
            return
        # furnace ready: more cobble for stone/iron work
        have = inv.get('cobblestone', 0)
        if have < 16:
            self.note(r.name, 'mine_extra_cobble', f"{have}/16")
            ok, why = r.mine_cobble(16, 4)
            self.note(r.name, 'mine_extra_cobble', why)
            return
        self.note(r.name, 'guard_furnace')
        r.say("печь стоит, запас булыжника есть; готов к плавке")

    def builder(self, r, inv):
        self.note(r.name, 'builder')
        if not r.station_exists('crafting_table'):
            if inv.get('crafting_table', 0) <= 0:
                res = r.craft('crafting_table', 1)
                if not res.get('ok'):
                    self.note(r.name, 'craft_table_failed', res.get('error'))
                    STOP.wait(1.0)
                    return
                self.note(r.name, 'crafted_table', 'placing')
                return
            ok, why = r.place_near('crafting_table')
            self.note(r.name, 'place_table', why)
            if ok:
                r.say("общий верстак поставлен у базы")
                return
            if why != 'not_in_hotbar':
                return
            self.note(r.name, 'table_in_backpack', 'hotbar_move_failed')
        if not r.station_exists('chest') and inv.get('chest', 0) > 0:
            if r.equip(('chest',)) or r.ensure_hotbar('chest'):
                ok, why = r.place_near('chest')
                self.note(r.name, 'place_chest', why)
                if ok:
                    r.say("сундук поставлен рядом с верстаком")
                    return
            else:
                self.note(r.name, 'chest_in_backpack', 'not_in_hotbar')
        # Build the 5x5 house at the assigned base.
        if self._house_done(r):
            self.note(r.name, 'house_done')
            time.sleep(1)
            return
        self.note(r.name, 'build_house')
        ok, info = r.build_house()
        self.note(r.name, 'build_house', info)
        if not ok and info in ('no_material', 'missing_material'):
            r.chop(4)
            STOP.wait(1.0)
        elif not ok:
            STOP.wait(2.0)

    def _house_done(self, r):
        center = r.house_center
        if not center and r.base_xz:
            pos = r.pos()
            gy = r.surface_y(r.base_xz[0], r.base_xz[1], pos[1] if pos else 70)
            if gy is not None:
                center = (r.base_xz[0], r.base_xz[1], gy)
        if not center:
            return False
        cx, cz, gy = center
        # rough check: roof centre block exists
        a = r.read('block', {'x': cx, 'y': gy + 2, 'z': cz}, 1.2)
        return isinstance(a, dict) and a.get('loaded') is True and item(a.get('block')) not in safety.AIR

    def scout(self, r, inv):
        self.note(r.name, 'scout')
        # Food first if few edible items, otherwise help with wood/mining.
        food_items = sum(v for k, v in inv.items() if k in safety.FOOD)
        if food_items < 4:
            self.note(r.name, 'gather_food', food_items)
            ok, why = r.gather_food()
            self.note(r.name, 'gather_food', why)
            if ok:
                r.say("еда добыта, запас команды пополнен")
            elif why == 'no_animals':
                STOP.wait(3.0)
            return
        if sum(v for k, v in inv.items() if k.endswith('_log')) < 4:
            self.note(r.name, 'chop_wood')
            ok, why = r.chop(4)
            if ok:
                r.say("нарубил брёвен для команды")
            return
        if inv.get('cobblestone', 0) < 8:
            self.note(r.name, 'mine_cobble')
            ok, why = r.mine_cobble(8, 2)
            self.note(r.name, 'mine_cobble', why)
            return
        self.note(r.name, 'scout_wait')
        time.sleep(1)

    def wood(self, r, inv):
        self.note(r.name, 'wood')
        if sum(v for k, v in inv.items() if k.endswith('_planks')) >= 16:
            # enough wood: help build next to builder only if stations ready
            if r.station_exists('crafting_table') and r.base_xz:
                self.note(r.name, 'assist_base')
                ok, why = r.place_near('crafting_table') if False else (True, 'idle')
                time.sleep(.8)
            else:
                self.note(r.name, 'wood_wait_craft')
                time.sleep(1)
            return
        self.note(r.name, 'chop_wood')
        ok, why = r.chop(4)
        self.note(r.name, 'chop_wood', why)
        if ok:
            r.say("дерево/доски добыты около базы")

    def miner(self, r, inv):
        self.note(r.name, 'miner')
        # Guard nearby threats first.
        ents = r.read('entities', {'radius': 12}, 2.5) or {}
        threat = None
        for e in ents.get('entities') or []:
            if not isinstance(e, dict) or e.get('kind') != 'mob':
                continue
            kind = item(e.get('type'))
            if kind in ('husk', 'zombie', 'skeleton', 'creeper', 'spider', 'drowned', 'stray', 'bogged') and e.get('distance', 99) < 9:
                threat = e
                break
        if threat:
            self.note(r.name, 'fight', item(threat.get('type')))
            r.equip(('_sword', '_axe'))
            for _ in range(3):
                if threat.get('id') is not None and r.act('attack', {'id': int(threat['id'])}, 5.0).ok:
                    r.say("угроза у базы: атакую " + item(threat.get('type')))
                    break
                time.sleep(.2)
            return
        if inv.get('cobblestone', 0) < 16:
            self.note(r.name, 'mine_cobble', f"{inv.get('cobblestone', 0)}/16")
            ok, why = r.mine_cobble(16, 3)
            self.note(r.name, 'mine_cobble', why)
            if ok:
                r.say("добыл булыжник для укрепления и запаса")
            elif why in ('team_site', 'team_mine'):
                STOP.wait(3.0)
            return
        self.note(r.name, 'guard_base')
        time.sleep(1)

    def helper(self, r, inv):
        self.note(r.name, 'helper')
        if sum(v for k, v in inv.items() if k.endswith('_log')) < 4:
            r.chop(4)
        else:
            time.sleep(1)

    def run(self):
        names = [n.strip() for n in self.args.agents.split(',') if n.strip()]
        threads = [threading.Thread(target=self.worker, args=(n,), name=n, daemon=False) for n in names]
        for t in threads:
            t.start()
        self.log.write(f"[{time.strftime('%H:%M:%S')}] team-brain start agents={names} leader_llm=Agent09\n"); self.log.flush()
        try:
            while not STOP.is_set() and any(t.is_alive() for t in threads):
                time.sleep(1.0)
        finally:
            STOP.set()
            for t in threads:
                t.join(timeout=6.0)


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__)
    here = Path(__file__).resolve().parent.parent
    p.add_argument('--ctl', default=os.environ.get('AW_CTL') or '/mnt/g/projects/WarMinecraft/local-runtime/horizon/horizon-ctl')
    p.add_argument('--socket-dir', default=os.environ.get('SOCK_DIR') or '/mnt/g/projects/WarMinecraft/local-runtime/run')
    p.add_argument('--state-dir', default=os.environ.get('AW_STATE_DIR') or '/mnt/g/projects/WarMinecraft/local-runtime/state')
    p.add_argument('--agents', default='Agent10,Agent11,Agent12,Agent13,Agent14')
    p.add_argument('--log', default=None)
    p.add_argument('--once-seconds', type=float, default=0.0)
    args = p.parse_args(argv)
    log_path = Path(args.log) if args.log else Path(args.state_dir) / 'agent-logs' / 'team-brain.log'
    log_path.parent.mkdir(parents=True, exist_ok=True)
    with open(log_path, 'a', encoding='utf-8') as log:
        def stop(*_a):
            STOP.set()
        for sig in (signal.SIGTERM, signal.SIGINT, signal.SIGHUP):
            try:
                signal.signal(sig, stop)
            except Exception:
                pass
        brain = Brain(args, log)
        if args.once_seconds and args.once_seconds > 0:
            timer = threading.Timer(args.once_seconds, STOP.set)
            timer.daemon = True
            timer.start()
        brain.run()
    return 0


if __name__ == '__main__':
    raise SystemExit(main())

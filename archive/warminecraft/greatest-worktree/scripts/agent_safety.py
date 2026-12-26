"""Shared offline-testable movement and station rules. Reads via the caller's own ctl only."""
from __future__ import annotations

import json
import math
import os
import re
import time
from pathlib import Path

STEP = 12
SITE_MIN, SITE_MAX = 150, 400
LOW_Y = 55  # conservative flag for this overworld; not a measured surface height
STATION_RADIUS = 16
STATIONS = ("crafting_table", "furnace", "chest", "barrel")
AIR = {"air", "cave_air", "void_air", "short_grass", "tall_grass", "fern", "dead_bush", "torch",
       # Passable ground cover/plants with no full collision (pale garden, meadows, flower forest).
       "leaf_litter", "pale_moss_carpet", "moss_carpet", "pale_hanging_moss", "hanging_roots",
       "wildflowers", "closed_eyeblossom", "open_eyeblossom", "dandelion", "poppy", "blue_orchid",
       "allium", "azure_bluet", "red_tulip", "orange_tulip", "white_tulip", "pink_tulip", "oxeye_daisy",
       "cornflower", "lily_of_the_valley", "wither_rose", "torchflower", "pink_petals", "sunflower",
       "lilac", "rose_bush", "peony", "large_fern", "snow", "seagrass", "vine", "glow_lichen"}
FLOOR = {"grass_block", "dirt", "coarse_dirt", "rooted_dirt", "podzol", "mycelium", "moss_block",
         "pale_moss_block", "mud", "basalt", "blackstone", "sand", "red_sand", "gravel", "clay",
         "sandstone", "red_sandstone", "terracotta", "snow_block",
         "stone", "cobblestone", "mossy_cobblestone", "andesite", "diorite", "granite", "tuff", "calcite",
         "deepslate", "cobbled_deepslate", "smooth_stone", "stone_bricks", "bricks", "packed_mud"}
FOOD = ("cooked_beef", "cooked_porkchop", "cooked_mutton", "cooked_chicken", "cooked_cod", "cooked_salmon",
        "bread", "baked_potato", "golden_carrot", "apple", "carrot", "beetroot", "melon_slice", "sweet_berries",
        "cookie", "pumpkin_pie", "dried_kelp", "beef", "porkchop", "mutton", "cod", "salmon", "potato", "chicken")
PASSIVE = {"cow", "pig", "sheep", "chicken", "rabbit", "horse", "donkey", "mule", "goat", "mooshroom",
           "salmon", "cod", "tropical_fish", "squid", "glow_squid", "camel", "turtle", "fox", "bee"}


class Refusal(Exception):
    def __init__(self, code, detail):
        self.code = code
        super().__init__(detail)


def number(x):
    return type(x) in (float, int) and -1e9 < x < 1e9


def xyz(p):
    return isinstance(p, (list, tuple)) and len(p) == 3 and all(number(v) for v in p)


def item(value):
    return value.lower().strip().removeprefix('minecraft:') if isinstance(value, str) else ''


def stacks(inv, section='hotbar'):
    return [item(s.get('item')) for s in (inv.get(section) or []) if isinstance(s, dict) and s.get('item')]


def equipped(inv):
    bar = stacks(inv)
    return (any(i.endswith(('_chestplate', '_leggings')) for i in stacks(inv, 'armor'))
            and 'torch' in bar and any(i in FOOD for i in bar)
            and any(i.endswith(('_sword', '_axe')) for i in bar) and any(i.endswith('_pickaxe') for i in bar))


def station_owner(agent, block):
    agent = (agent or '').removeprefix('W_').removeprefix('R_')
    if agent in ('Agent09', 'Agent10', 'Agent11', 'Agent12', 'Agent13', 'Agent14'):
        return 'Agent11' if block == 'furnace' else 'Agent10'
    if agent in ('Agent01', 'Agent02', 'Agent03', 'Agent04', 'Agent05', 'Agent06'):
        return 'Agent03' if block == 'furnace' else 'Agent02'
    return agent


def valid_bed(p):
    return isinstance(p, list) and xyz(p) and all(type(v) is int for v in p)


def _env_xz(name):
    try:
        x, z = (int(v.strip()) for v in os.environ.get(name, '').split(','))
        return x, z
    except (TypeError, ValueError):
        return None


def spawn_xz():
    """Operator-supplied Overworld spawn only. Never infer it from chat or an old seed."""
    try:
        x, z = map(int, os.environ.get('AW_SPAWN_XZ', '').split(','))
        return (x, z) if number(x) and number(z) else None
    except ValueError:
        return None


def match_info(path):
    try:
        data = json.loads(Path(path).read_text(encoding='utf-8')) if path else {}
    except (OSError, ValueError):
        data = {}
    if not isinstance(data, dict) or data.get('phase', 'peace') not in ('peace', 'war', 'ended'):
        data = {}
    beds = data.get('bed_pos')
    return {'phase': data.get('phase', 'peace'), 'winner': data.get('winner'),
            'bed_pos': {k: beds[k] for k in ('wolves', 'ravens') if isinstance(beds, dict) and valid_bed(beds.get(k))}}


def identified_enemy(agent, hit):
    wolves = station_owner(agent, 'crafting_table') == 'Agent10'
    ids = range(1, 7) if wolves else range(9, 15)
    prefix = 'R_' if wolves else 'W_'
    name = hit.get('name') or hit.get('username') or hit.get('profile_name')
    return isinstance(name, str) and name.removeprefix(prefix) in {f'Agent{i:02d}' for i in ids}


def nearest_station(data, origin, radius=STATION_RADIUS):
    if not isinstance(data, dict) or not isinstance(data.get('nearest'), list) or not xyz(origin):
        raise Refusal('station_unknown', 'Нет данных о станции; проверь место позже.')
    candidates = []
    for row in data['nearest']:
        pos = row.get('pos') if isinstance(row, dict) else None
        if not xyz(pos):
            raise Refusal('station_unknown', 'Неизвестные координаты станции.')
        # find-block uses the eye and a cube; !craft uses feet → block centre and a sphere.
        dist = math.dist(origin, [v + .5 for v in pos])
        if dist <= radius:
            candidates.append((dist, pos))
    return min(candidates, default=None)


def surface_log(pos, origin):
    return (xyz(pos) and xyz(origin) and pos[1] >= LOW_Y and origin[1] >= LOW_Y
            and -1 <= pos[1] - math.floor(origin[1]) <= 4)


def chat_fact(text):
    """Block only obvious false mechanics/extreme roleplay/spam, not normal team coordination."""
    body = re.sub(r'^(?:/teammsg|/team|/tm|!teammsg|!team)\s+', '', text)
    false_claim = (
        re.search(r'зомби.{0,24}(?:лезут|бегут|идут|тянутся) на свет|свет (?:притягивает|манит|привлекает) (?:мобов|зомби|врагов)', body)
        or re.search(r'земл\w*.{0,30}(?:не\s*устойчив|неустойчив|осыпа|обвал|пада\w*)|'
                     r'(?:камень|камен\w*|доск\w*|бревн\w*|руд\w*).{0,25}(?:падают|обвал|осыпа)', body, re.I))
    theatre = re.search(r'\b(?:sos|сос)\b|^\s*крик\s*:|!!|^\[[^\]]+\]\s*крик', body, re.I)
    if not body.strip() or len(body) > 200 or false_claim or theatre:
        raise Refusal('chat_facts', 'Пиши коротко по делу: кто, что нашёл или делает, где, что нужно. Без выдуманных механик и ролевых криков.')
    return body.strip()


def safe_floor(block):
    return block in FLOOR or block.endswith(('_planks', '_ore', '_terracotta', '_concrete', '_wool', '_sandstone', '_moss_block'))


def walk(origin, target, read, *, near=.6, geared=False, max_step=STEP):
    """Validate a short corridor, not just the endpoint. Return a standable cell near the goal.

    The game still owns A*. Never pass a distant log, a wall, or an unchecked void to the planner.
    """
    if not xyz(origin) or not xyz(target) or not number(near) or not .3 <= near <= 2.5:
        raise Refusal('bad_step', 'Нужны координаты и near=0.3..2.5.')
    x, y, z = map(math.floor, origin)
    tx, ty, tz = target
    dx, dz = math.floor(tx) - x, math.floor(tz) - z
    if math.hypot(dx, dz) > max_step or not (-2 if geared else -1) <= ty - y <= 2:
        raise Refusal('step_limit', 'Сократи шаг до 4–6 блоков по поверхности; вниз максимум 1, вверх 2.')
    lower = y - 2 if geared else max(min(y, LOW_Y), y - 1)
    if ty < lower:
        raise Refusal('deep_step', 'Только горизонтально или вверх к выходу.')
    start_y = y
    steps = max(abs(dx), abs(dz))
    if not steps:
        raise Refusal('bad_step', 'Уже на этом столбце; выбери соседний уступ.')
    for i in range(1, steps + 1):
        px, pz = x + round(dx * i / steps), z + round(dz * i / steps)
        foot = read(px, y, pz)
        if safe_floor(foot):
            y += 1
            foot = read(px, y, pz)
        elif foot in AIR:
            below = read(px, y - 1, pz)
            if below in AIR and y > lower:
                y -= 1
                below = read(px, y - 1, pz)
            if not safe_floor(below):
                raise Refusal('unsafe_ground', 'Провал, жидкость или ненадёжный пол. Обойди по краю.')
        if y > start_y + 2 or foot not in AIR or read(px, y + 1, pz) not in AIR:
            raise Refusal('obstacle', 'Нет прохода в два блока; шаг вбок или на соседний уступ.')
        if math.dist((px, y, pz), (math.floor(tx), ty, math.floor(tz))) <= near:
            return px, y, pz
    raise Refusal('bad_step', 'Высота цели не совпадает с полом; проверь соседнюю точку.')


class Worksite:
    """One active excavation or build section. Only actual successful changes advance the edge."""
    def __init__(self):
        self.clear()

    def clear(self):
        self.kind = self.start = self.edge = None
        self.changed = set()
        self.blocked = set()
        self.expires = self.stone = 0

    def snapshot(self):
        if self.kind and time.monotonic() < self.expires:
            return dict(kind=self.kind, start=self.start, edge=self.edge, steps=len(self.changed), stone=self.stone)
        return None

    def check(self, kind, target):
        if not kind or not self.snapshot():
            return
        dx, dy, dz = (abs(a-b) for a,b in zip(target, self.edge))
        adjacent = dx+dz <= 1 and dy <= 2 if self.kind == 'dig' else dx+dz <= 3 and dy <= 3
        if kind != self.kind or not adjacent:
            raise Refusal('resume_site', f'Продолжи участок {self.start}, край {self.edge}. Проверь соседний блок, не начинай второй.')

    def outcome(self, kind, target, ok, data):
        if kind and not ok and self.snapshot():
            self.blocked.add(target)
            if len(self.blocked) >= 2:
                self.clear()
                return 'blocked'
        if not ok:
            return None
        if kind:
            if not self.snapshot():
                self.clear()
                self.kind, self.start = kind, target
            self.blocked.clear()
            self.changed.add(target)
            self.edge = target
            self.expires = time.monotonic() + 150
        if self.kind == 'dig' and self.snapshot():
            gained = data.get('picked_up') or data.get('inventory_change') or {}
            if isinstance(gained, dict):
                self.stone += sum(n for k,n in gained.items() if item(k) in ('cobblestone', 'cobbled_deepslate')
                                  and type(n) is int and n > 0)
        if self.stone >= 3:
            self.clear()
            return 'stone_ready'
        return None


class ActionGuard:
    """Per-proxy policy. read(name, args) is deadline-bound and cannot perform actions."""

    def __init__(self, agent, status_file=None, danger_health=8, coord_file=None):
        self.agent = agent or ''
        self.status_file = status_file
        self.team = 'wolves' if station_owner(self.agent, 'crafting_table') == 'Agent10' else 'ravens'
        self.last_chat = -math.inf
        self.recent_chat = {}
        self.placed = {}
        self.escape_until = 0
        self.danger_health = max(0, danger_health)
        self.origin = spawn_xz()
        self.site = Worksite()
        self.pending = None
        self.phase = None
        self.coord_file = (Path(coord_file) if coord_file and os.environ.get('AW_NO_TEAM_CLAIM') != '1' else None)
        self.mine_xz = _env_xz('AW_MINE_XZ')
        self.base_xz = _env_xz('AW_BASE_XZ')

    def _team_claim(self):
        """Read this team's active dig claim from a small shared file (None if stale/mine/absent)."""
        if not self.coord_file:
            return None
        try:
            data = json.loads(self.coord_file.read_text(encoding='utf-8'))
            claim = data.get(self.team) if isinstance(data, dict) else None
        except (OSError, ValueError):
            return None
        if not isinstance(claim, dict) or claim.get('agent') == self.agent:
            return None
        if type(claim.get('ts')) not in (int, float) or time.time() - float(claim['ts']) > 120:
            return None
        start, edge = claim.get('start'), claim.get('edge')
        if not xyz(start) or not xyz(edge):
            return None
        return claim.get('agent') or 'союзник', start, edge

    def publish_team_site(self, end=False):
        """Atomically share/release the team's active dig site; fail-open on FS errors."""
        if not self.coord_file:
            return
        lock = self.coord_file.with_name(self.coord_file.name + '.lock')
        held = False
        try:
            self.coord_file.parent.mkdir(parents=True, exist_ok=True)
            for _ in range(40):
                try:
                    fd = os.open(str(lock), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                    os.close(fd)
                    held = True
                    break
                except FileExistsError:
                    try:
                        if time.time() - lock.stat().st_mtime > 2:
                            lock.unlink()
                    except OSError:
                        pass
                    time.sleep(.01)
            if not held:
                return
            try:
                data = json.loads(self.coord_file.read_text(encoding='utf-8'))
                if not isinstance(data, dict):
                    data = {}
            except (OSError, ValueError):
                data = {}
            snap = self.site.snapshot()
            if snap and snap.get('kind') == 'dig' and not end:
                data[self.team] = {'agent': self.agent, 'start': list(snap['start']),
                                   'edge': list(snap['edge']), 'steps': snap['steps'], 'ts': time.time()}
            if end:
                data.pop(self.team, None)
            elif not snap:
                claim = data.get(self.team)
                if isinstance(claim, dict) and claim.get('agent') == self.agent:
                    data.pop(self.team, None)
            tmp = self.coord_file.with_name(self.coord_file.name + f'.{os.getpid()}.tmp')
            tmp.write_text(json.dumps(data, ensure_ascii=False), encoding='utf-8')
            os.replace(tmp, self.coord_file)
        except OSError as exc:
            if os.environ.get('AW_COORD_DEBUG'):
                import sys
                print(f'coord publish error: {exc}', file=sys.stderr)
        finally:
            if held:
                try:
                    lock.unlink()
                except OSError:
                    pass

    def _station(self, name, read, origin, crafting=False):
        group = ('chest', 'barrel') if name in ('chest', 'barrel') else (name,)
        for kind in group:
            found = nearest_station(read('find_block', {'block': kind, 'radius': STATION_RADIUS + 2}), origin)
            if found:
                raise Refusal('station_exists', f'{kind} уже есть: {found[1]}. Подойди к общей станции, не дублируй.')
        owner = station_owner(self.agent, name)
        if owner != self.agent:
            raise Refusal('station_owner', f'{name}: отвечает {owner}. Передай материалы, займись деревом/едой.')
        if time.monotonic() < self.placed.get(group[0], 0):
            raise Refusal('station_pending', 'Уже ставили; дождись обновления блоков.')
        if crafting:
            counts = read('inventory', {}).get('counts')
            if not isinstance(counts, dict) or any(item(k) in group and v for k, v in counts.items()):
                raise Refusal('station_carried', 'Проверь уже имеющуюся станцию в инвентаре.')

    def check(self, name, args, read):
        """Return validated wire arguments, or raise Refusal before any action."""
        self.pending = None
        craft = ''
        if name == 'select':
            slot = item(str(args.get('slot','')))
            if slot in tuple(str(i) for i in range(1, 10)):
                hotbar = read('inventory', {}).get('hotbar') or []
                if len(hotbar) >= int(slot):
                    slot = item(hotbar[int(slot)-1].get('item'))
            if slot in STATIONS:
                raise Refusal('station_in_hand', 'Станция не инструмент. Для установки используй place с item; выбери кирку, меч или пустой слот.')
            return args
        if name == 'chat':
            text = ' '.join(str(args.get('text', '')).split()).lower()
            words = text.split()
            if len(words) >= 2 and words[0] == '!craft':
                craft = item(words[1])
                if craft not in STATIONS:
                    return args
                if len(words) > 2 and words[2:] != ['1']:
                    raise Refusal('station_count', 'Только одна общая станция.')
            elif words and words[0] in ('!deposit', '!take', '!smelt', '!eat', '!team'):
                return args
            else:
                body = chat_fact(text)
                now = time.monotonic()
                self.recent_chat = {s: t for s, t in self.recent_chat.items() if now - t < 30}
                urgent = body.lower().startswith(('тревога', 'крипер', 'скелет', 'кадавр', 'нужна помощь'))
                fact = re.sub(r'\d+(?:[.,]\d+)?', '#', body.lower())
                if fact in self.recent_chat or now - self.last_chat < (2 if urgent else 5):
                    raise Refusal('chat_cooldown', 'Это сообщение уже было или прошло меньше 5 с. Продолжай действие; новое короткое сообщение можно позже.')
                self.last_chat = self.recent_chat[fact] = now
                return args
        elif name == 'find_block':
            if not item(args.get('block')).endswith(('_log', '_wood')):
                return args
            radius = args.get('radius', 24)
            if type(radius) is not int or radius < 1:
                raise Refusal('bad_radius', 'radius: положительное целое.')
            return dict(args, radius=min(24, radius))
        elif name == 'collect':
            radius = args.get('radius', 2)
            if not number(radius) or radius <= 0:
                raise Refusal('bad_radius', 'Выбери дроп рядом.')
            return dict(args, radius=min(2, radius))
        elif name not in ('goto', 'place', 'break', 'interact', 'use_item', 'hunt', 'attack'):
            return args

        state = read('state', {})
        player = state.get('player') or {}
        pos = player.get('position') or player.get('block_pos')
        if state.get('screen') != 'playing' or state.get('busy') or not xyz(pos):
            raise Refusal('not_ready', 'Нет позиции/клиент занят. Дождись свежего снимка.')
        held = item((state.get('held') or {}).get('item'))
        block = craft or (item(args.get('item')) if name == 'place' else '') or held
        status = match_info(self.status_file)
        if self.phase != status['phase']:
            if self.site.snapshot() and self.site.kind == 'dig':
                self.publish_team_site(end=True)
            self.site.clear()
            self.phase = status['phase']
        if status['phase'] == 'ended':
            raise Refusal('ended', 'Матч окончен.')
        near_start = self.origin and math.hypot(pos[0] - self.origin[0], pos[2] - self.origin[1]) < 32
        no_site = self.status_file and status['phase'] == 'peace' and self.team not in status['bed_pos']
        if name in ('place', 'interact', 'use_item', 'chat'):
            if block in STATIONS:
                self._station(block, read, pos, bool(craft))
                if no_site and block in ('chest', 'barrel') and near_start:
                    raise Refusal('no_site', 'Сначала найди безопасную площадку подальше от старта. Переносной верстак допустим.')
                if not craft:
                    if name != 'place':
                        raise Refusal('station_place', 'Станции ставь только через place, не через UI.')
                    self.placed['chest' if block == 'barrel' else block] = time.monotonic() + 3
            elif name == 'place' and (safe_floor(block) or block.endswith(('_fence', '_wall', '_door', '_fence_gate', '_log'))):
                # Keep an escape step possible. No fortifying a fictional bed, no sand/gravel cover.
                hurt = (player.get('hurt_time') or 0) > 0
                if no_site and block.endswith(('_fence', '_wall', '_fence_gate')):
                    raise Refusal('no_site', 'Нет bed_pos: ограда не защищает цель. Для спасения используй твёрдое укрытие.')
                if block in ('sand', 'red_sand', 'gravel'):
                    raise Refusal('falling_block', 'Для опоры нужен твёрдый блок, не песок/гравий.')
                if no_site and not hurt and pos[1] >= LOW_Y and time.monotonic() >= self.escape_until:
                    nearby = read('entities', {'radius': 8}).get('entities') or []
                    if not any(item(e.get('type')) in ('skeleton','stray','creeper','husk','zombie','drowned','spider','pillager')
                               for e in nearby if isinstance(e, dict)):
                        raise Refusal('no_site', 'Нет цели обороны. Ищи ресурсы и площадку, не строй периметр.')
                    self.escape_until = time.monotonic() + 10
                cell = tuple(args.get(k) for k in 'xyz')
                if (status['phase']=='peace' and not hurt and pos[1]>=LOW_Y and xyz(cell)
                        and time.monotonic() >= self.escape_until):
                    self.site.check('build', cell)
                    self.pending = ('build', cell)
            return args

        hp, food = player.get('health'), player.get('food')
        critical = not number(hp) or hp <= self.danger_health or (number(food) and food <= 6)
        if name in ('hunt', 'attack'):
            entities = read('entities', {'radius': 6}).get('entities') or []
            hit = next((e for e in entities if isinstance(e, dict) and type(args.get('id')) is int
                        and e.get('id') == args['id'] and e.get('health', 0) > 0), None)
            if not hit or hit.get('kind') in ('item', 'orb') or item(hit.get('type')) in ('', 'creeper'):
                raise Refusal('unsafe_target', 'Нужен свежий id. От крипера отойди.')
            if hit.get('kind') == 'player' or item(hit.get('type')) == 'player':
                if status['phase'] != 'war' or not identified_enemy(self.agent, hit):
                    raise Refusal('player_unverified', 'Не бей игрока без подтверждения имени, команды и war.')
            passive = item(hit.get('type')) in PASSIVE
            if name == 'hunt' and (not passive and critical or not xyz(hit.get('pos'))
                                   or abs(hit['pos'][1] - pos[1]) > 1 or hit.get('distance', 99) > 3.5):
                raise Refusal('hunt_range', 'Не преследуй. Вблизи attack по id, иначе укрытие.')
            return args

        target = tuple(args.get(key) for key in 'xyz')
        if not xyz(target):
            raise Refusal('bad_step', 'Нет координат.')
        if name == 'break':
            if target[1] < math.floor(pos[1]) and all(math.floor(pos[i]) == target[i] for i in (0, 2)):
                raise Refusal('underfoot', 'Не копай под собой; сделай боковую ступень.')
            material = item(read('block', dict(zip('xyz', target))).get('block'))
            if held in STATIONS:
                raise Refusal('station_in_hand', 'Убери станцию из руки. Для камня — кирка, для дерева — топор или пустой слот.')
            if material.endswith(('_log', '_wood')) and not surface_log(target, pos):
                raise Refusal('deep_log', 'Не копай к подземному бревну. Найди выход.')
            if material.endswith('_bed'):
                enemy = status['bed_pos'].get('ravens' if self.team == 'wolves' else 'wolves')
                if (status['phase'] != 'war' or not enemy or enemy[1] != target[1]
                        or abs(target[0]-enemy[0]) + abs(target[2]-enemy[2]) > 1):
                    raise Refusal('protected_bed', 'Только назначенная чужая кровать в war.')
            if (material in ('stone', 'deepslate', 'cobblestone', 'sandstone', 'red_sandstone') or material.endswith('_ore')) and not held.endswith('_pickaxe'):
                raise Refusal('need_pickaxe', 'Без кирки нет добычи. Выбери кирку или начни с дерева.')
            if (no_site and material in FLOOR and target[1] < math.floor(pos[1]) and pos[1] >= LOW_Y
                    and not held.endswith('_pickaxe') and not player.get('hurt_time')
                    and time.monotonic() >= self.escape_until and not any(k.endswith('_pickaxe') for k in stacks(read('inventory', {})))):
                raise Refusal('need_pickaxe', 'Сначала получи кирку для камня, не начинай новую яму без инструмента.')
            if (status['phase'] == 'peace' and pos[1] >= LOW_Y and not player.get('hurt_time')
                    and target[1] <= math.floor(pos[1])+1
                    and (material in FLOOR or material.endswith('_ore'))):
                centers = []
                if self.mine_xz:
                    centers.append((self.mine_xz, 9.0))
                if self.base_xz:
                    centers.append((self.base_xz, 7.0))
                own_bed = status.get('bed_pos', {}).get(self.team)
                if valid_bed(own_bed):
                    centers.append(((own_bed[0], own_bed[2]), 10.0))
                if centers and not any(math.hypot(target[0] - cx, target[2] - cz) <= radius
                                       for (cx, cz), radius in centers):
                    where = list(self.mine_xz) if self.mine_xz else list(self.base_xz or (own_bed or [0, 0, 0])[:2])
                    raise Refusal('mine_site',
                                  f'В «Заре» землю и камень для ресурсов не рой траншеей тут: '
                                  f'общая выработка у {where} (или у своей базы). Иди туда; '
                                  'укрытие у базы строить можно.')
                claim = self._team_claim()
                own_site = bool(self.site.snapshot() and self.site.kind == 'dig')
                if claim and not own_site:
                    who, start, edge = claim
                    dx, dy, dz = (abs(target[i] - edge[i]) for i in range(3))
                    if dx + dz > 1 or dy > 2:
                        raise Refusal('team_site',
                                      f'Команда уже копает у {list(start)}, край {list(edge)} ({who}). '
                                      'Не открывай вторую яму: помоги у общего спуска или займись другим делом.')
                if self.site.kind == 'dig' or time.monotonic() >= self.escape_until:
                    self.site.check('dig', target)
                elif self.site.kind == 'build':
                    return args  # emergency exit, resume the build afterwards
                self.pending = ('dig', target)
            return args
        if args.get('direct'):
            # A model asking for a straight line still gets the checked route, never a shortcut.
            args = {k: v for k, v in args.items() if k != 'direct'}
        geared = not critical and (pos[1] < LOW_Y + 2 or target[1] < math.floor(pos[1])-1) and equipped(read('inventory', {}))
        limit = 3 if critical else (4 if pos[1] < LOW_Y else STEP)

        def probe(x, y, z):
            data = read('block', dict(x=x, y=y, z=z))
            if data.get('loaded') is not True or not data.get('block'):
                raise Refusal('unknown_ground', 'Неизвестная опора; выбери загруженный участок.')
            return item(data['block'])

        from agent_route import route
        walk_args = dict(near=args.get('near', .6), geared=geared, max_step=limit)
        try:
            x, y, z = route(pos, target, probe, **walk_args)
        except Refusal as error:
            if error.code in ('unsafe_ground', 'obstacle'):
                self.escape_until = time.monotonic() + 12
            raise
        bounded = dict(args, x=x, y=y, z=z, near=.6)
        bounded.pop('direct', None)
        return bounded

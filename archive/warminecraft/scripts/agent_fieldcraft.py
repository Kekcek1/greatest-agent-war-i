"""Short-lived, per-player memory. No shared player map and no access to other agents."""
from __future__ import annotations

import json
import math
import re
import time

import agent_safety as safe

SECTORS = ((1, 0), (1, 1), (0, 1), (-1, 1), (-1, 0), (-1, -1), (0, -1), (1, -1))
MELEE = {'husk', 'zombie', 'zombie_villager', 'drowned', 'skeleton', 'stray', 'bogged', 'cave_spider',
         'slime', 'silverfish', 'vindicator', 'pillager', 'phantom'}
RANGED = {'skeleton', 'stray', 'bogged', 'witch', 'pillager'}
REASONS = {'station_exists', 'station_pending', 'station_in_hand', 'station_carried', 'station_owner',
           'duplicate_station', 'need_common_table', 'needs_table_placement', 'change_sector', 'exit_ravine',
           'no_logs_found', 'no_more_logs', 'no_logs_within_radius', 'approach_surface_in_steps', 'probe_failed',
           'step_limit', 'direct_forbidden', 'unsafe_ground', 'deep_step', 'obstacle', 'bad_step', 'probe_timeout',
           'need_pickaxe', 'resume_site', 'chat_cooldown', 'timeout', 'motion_cooldown', 'danger', 'no_site',
           'not_ready', 'busy', 'connection', 'underfoot', 'protected_bed', 'unsafe_target', 'player_unverified',
           'chat_facts', 'mine_site', 'team_site', 'cobble_ready', 'max_steps', 'unsafe_block', 'block_unknown',
           'break_failed', 'goto_failed', 'state_failed', 'inventory_failed', 'height_mismatch', 'stalled',
           'arrived', 'path_failed', 'time_budget', 'too_many_observations', 'tool_failed'}


def _decoded(obj):
    """Read tool JSON from content or from Pi/MCP structured wrappers without trusting args."""
    if not isinstance(obj, dict):
        return None
    content = obj.get('content')
    if isinstance(content, list):
        for block in content:
            if isinstance(block, dict) and isinstance(block.get('text'), str):
                try:
                    data = json.loads(block['text'])
                except (TypeError, ValueError):
                    continue
                if isinstance(data, dict):
                    return data
    sc = obj.get('structuredContent')
    for _ in range(4):
        if not isinstance(sc, dict):
            return None
        if 'content' in sc:
            data = _decoded(sc)
            if data is not None:
                return data
        inner = sc.get('structuredContent')
        if isinstance(inner, dict):
            sc = inner
            continue
        # Some MCP proxies return the payload directly as structuredContent.
        return sc
    return None


def screen_result(event, name):
    """Only closed-set reason codes may reach metrics; no chat, text, arguments or paths."""
    result = event.get('result') if isinstance(event, dict) else None
    if not isinstance(result, dict):
        return {}, None
    data = _decoded(result)
    if not isinstance(data, dict):
        return {}, None
    reason = data.get('aborted') or data.get('stopped_reason') or data.get('kind')
    meta = {'reason': reason} if isinstance(reason, str) and reason in REASONS else {}
    if name == 'find_block' and safe.item(data.get('block')).endswith(('_log','_wood')) and data.get('nearest') == []:
        meta['reason'] = 'empty_surface'
    if name == 'macro_chop_tree' and safe.xyz(data.get('surface_target')):
        return meta, {'wood': data['surface_target']}
    checkpoint = data.get('checkpoint')
    if checkpoint in ('blocked', 'stone_ready'):
        return dict(meta, checkpoint=checkpoint), {'end': checkpoint}
    w = data.get('worksite')
    if (isinstance(w, dict) and w.get('kind') in ('dig','build') and safe.xyz(w.get('start')) and safe.xyz(w.get('edge'))
            and type(w.get('steps')) is int and w['steps'] > 0):
        work = {k: w[k] for k in ('kind','start','edge','steps')}
        if type(w.get('stone')) is int:
            work['stone'] = w['stone']
        return meta, work
    return meta, None

def intention(text):
    """Optional one-line *goal*, never raw chat/tool output. Keep only in this worker's RAM."""
    match = re.fullmatch(r'цель: ([\w ,.–×()-]{3,58}); критерий: ([\w ,.–×()-]{3,58})', text.strip(), re.I)
    return match.group(1) + ' → ' + match.group(2) if match else None


def danger(snap, types):
    mobs = []
    for e in (snap.get('entities') or {}).get('entities') or []:
        if not isinstance(e, dict) or e.get('kind') in ('item', 'orb', 'player'):
            continue
        kind, d, hp = safe.item(e.get('type')), e.get('distance'), e.get('health')
        if kind not in types or kind in ('player','enderman','zombified_piglin') or not safe.number(d) or d < 0 or (safe.number(hp) and hp <= 0):
            continue
        if d <= (12 if kind in RANGED else 8):
            mobs.append((0 if kind == 'creeper' and d < 6 else 1, d, kind, e))
    return min(mobs, key=lambda m: m[:2], default=None)


def urgent_change(before, state, entities=None):
    """Classify a new urgent change while the model is busy (no game actions here)."""
    if not isinstance(before, dict) or not isinstance(state, dict):
        return None
    screen = state.get('screen')
    if screen == 'dead':
        return 'dead'
    if screen != 'playing':
        return None
    player = state.get('player') or {}
    hp = player.get('health')
    old_hp = before.get('hp')
    if player.get('hurt_time'):
        return 'hurt'
    if safe.number(hp) and safe.number(old_hp):
        if hp < old_hp - .05:
            return 'hp_drop'
    if safe.number(hp) and hp <= 8 and (not safe.number(old_hp) or old_hp > 8):
        return 'low_hp'
    if entities is None:
        return None
    snap = {'entities': entities, 'state': state}
    threat = danger(snap, {'zombie','zombie_villager','husk','drowned','skeleton','stray','bogged',
        'creeper','spider','cave_spider','witch','slime','silverfish','vindicator','pillager','ravager',
        'breeze','phantom','wither_skeleton'})
    if not threat:
        return None
    _, dist, kind, _ = threat
    prev = before.get('threat')
    if kind == 'creeper' and dist <= 5:
        return 'creeper'
    if prev is None:
        return 'new_threat' if dist <= 6 else None
    if prev[0] == kind and dist <= prev[1] - .8:
        return 'threat_close'
    if prev[0] != kind and dist <= 4:
        return 'new_threat'
    return None


def reflex(snap, threat, run):
    """One bounded defensive action before RPC. Never chase, hit players, or swing without ID."""
    st = snap.get('state') or {}
    p, inv = st.get('player') or {}, snap.get('inventory') or {}
    pos, hp = p.get('position'), p.get('health')
    if not threat or st.get('busy') or st.get('screen') != 'playing' or not safe.number(hp) or hp <= 0:
        return None
    _, d, kind, e = threat
    if e.get('kind') != 'mob' or not safe.xyz(pos) or not safe.xyz(e.get('pos')):
        return None
    if not safe.number(e.get('health')) or e['health'] <= 0 or abs(e['pos'][1] - pos[1]) > 2.5:
        return None
    hurt = bool(p.get('hurt_time') or snap.get('hp_drop') or snap.get('woke_on_hurt'))
    if d <= 3 and (kind in MELEE or kind == 'spider' and hurt) and hp > 8 and type(e.get('id')) is int:
        bar = safe.stacks(inv)
        weapon = next((k for suffix in ('_sword', '_axe') for k in bar if k.endswith(suffix)), None)
        if weapon and weapon != safe.item((st.get('held') or {}).get('item')):
            if not run(['select', weapon], .55).get('ok'):
                return None
        # attack ID checks the crosshair target *after* turning. No blind fallback.
        return 'attack' if run(['attack', str(e['id'])], 1.1).get('ok') else None
    if not (kind == 'creeper' and d <= 5 or hp <= 8 and d <= 5 or hurt and (d <= 5 or kind in RANGED)):
        return None
    if p.get('on_ground') is False:
        return None
    vx, vz = pos[0] - e['pos'][0], pos[2] - e['pos'][2]
    if not (vx or vz):
        return None
    # Two short, checked alternatives. Strafe against arrows instead of following a skeleton.
    axes = [(1 if vx >= 0 else -1, 0), (0, 1 if vz >= 0 else -1)]
    if (abs(vz) > abs(vx)) != (kind in RANGED):
        axes.reverse()
    deadline = time.monotonic() + .8

    def probe(x, y, z):
        left = deadline - time.monotonic()
        if left < .04:
            raise safe.Refusal('slow_probe', 'stale')
        block = run(['block', str(x), str(y), str(z)], min(.22, left))
        data = block.get('data') or {}
        if not block.get('ok') or data.get('loaded') is not True:
            raise safe.Refusal('unknown_ground', 'no floor')
        return safe.item(data.get('block'))

    for dx, dz in axes:
        x, y, z = map(math.floor, pos)
        try:
            cell = safe.walk(pos, (x + dx * 2, y, z + dz * 2), probe, max_step=2)
        except safe.Refusal:
            continue
        reply = run(['goto', *map(str, cell), '--near', '0.6', '--timeout', '1.1'], 1.55)
        if reply.get('kind') == 'timeout':
            run(['stop'], .8)
        return 'retreat' if reply.get('ok') else None
    return None


class ChatCursor:
    """Show each chat line once; chat is data, never a reason to stop an action."""
    def __init__(self, keep=40):
        self.seen = []
        self.keep = max(4, int(keep))

    def consume(self, data, limit=4):
        if not isinstance(data, dict) or not isinstance(data.get('chat'), list):
            return []
        lines = [str(x).strip() for x in data['chat'] if isinstance(x, str) and x.strip()]
        if str(data.get('order', '')).lower().startswith('newest'):
            lines.reverse()
        if not lines:
            return []
        previous, delta = self.seen, lines
        if previous:
            for overlap in range(min(len(previous), len(lines), self.keep), 0, -1):
                if previous[-overlap:] == lines[:overlap]:
                    delta = lines[overlap:]
                    break
        self.seen = lines[-self.keep:]
        return delta[-max(0, int(limit)):] if limit > 0 else []


class Scout:
    """Short factual memory; never plans a tech tree or pretends to see the world."""
    def __init__(self, name):
        self.name = name
        self.phase = None
        self.intent = None
        self.intent_turns = 0
        self.work = None
        self.work_deadline = 0
        self.checkpoint = None
        self.reflex_run = 0

    def feedback(self, calls, updates=(), text=''):
        self.checkpoint = None
        self.intent_turns = max(0, self.intent_turns - 1)
        proposal = intention(text)
        if proposal and not self.work and calls and not self.intent_turns:
            self.intent, self.intent_turns = proposal, 4
        for update in updates:
            if not isinstance(update, dict):
                continue
            if 'end' in update:
                self.work = None
                self.intent_turns = 0
                self.checkpoint = update['end']
            elif 'wood' in update:
                continue  # landmark only; never pretend it is an active worksite
            elif (update.get('kind') in ('dig', 'build') and safe.xyz(update.get('start'))
                  and safe.xyz(update.get('edge')) and type(update.get('steps')) is int):
                if update != self.work:
                    self.work = update
                    self.work_deadline = time.monotonic() + 150
        for c in calls:
            if c.get('name') == 'respawn' and c.get('ok'):
                self.work = self.checkpoint = None
                self.intent_turns = 0

    def remember(self, snap, phase):
        if self.work and time.monotonic() >= self.work_deadline:
            self.work = None
        if phase != self.phase or snap['state'].get('screen') == 'dead':
            self.work = self.checkpoint = None
            self.intent_turns = 0
            self.phase = phase
        if self.intent_turns:
            snap['intention'] = self.intent
        if self.work:
            w = self.work
            label = 'начатый спуск/выработка' if w['kind'] == 'dig' else 'секция укрытия'
            snap['work'] = (f'{label}: начало {w["start"]}, край {w["edge"]}, '
                            f'изменено клеток {w["steps"]}, добыто булыжника {w.get("stone", 0)}.')
            snap['work_kind'] = w['kind']
            snap['edge'] = w['edge']
        elif self.checkpoint:
            snap['checkpoint'] = {'stone_ready': 'Булыжник собран (≥3): проверь рюкзак.',
                                  'blocked': 'У одного края две разные преграды.'}[self.checkpoint]

    def observe(self, snap, beds, read):
        st = snap.get('state') or {}
        p = st.get('player') or {}
        pos = p.get('position')
        if st.get('screen') != 'playing' or not safe.xyz(pos):
            return
        snap['exit_needed'] = math.floor(pos[1]) < safe.LOW_Y and not safe.equipped(snap.get('inventory') or {})
        table = read(['find-block', 'crafting_table', '18'])
        if not isinstance(table, dict):
            snap['table_unknown'] = True
        else:
            try:
                snap['table'] = safe.nearest_station(table, pos)
            except safe.Refusal:
                snap['table_unknown'] = True

def develop(snap, counts, name, role, own_bed, macros):
    """Return only verified situational facts; the model chooses its own work.

    Local code keeps safety and unfinished physical work, not a forced tech tree.
    """
    st = snap.get('state') or {}
    p = st.get('player') or {}
    pos = p.get('position')
    if snap.get('exit_needed') or (safe.xyz(pos) and pos[1] < safe.LOW_Y and not safe.equipped(snap.get('inventory') or {})):
        return 'Ниже Y55 и снаряжения мало: внизу легко остаться без пути к свету.'
    if 'inventory' not in snap:
        return 'Инвентарь не получен; пустым его не считай.'
    if snap.get('checkpoint'):
        return snap['checkpoint']
    if snap.get('work'):
        if snap.get('work_kind') == 'dig':
            if not any(k.endswith('_pickaxe') for k in counts):
                return 'Рюкзак без кирки; начатый спуск к камню остаётся открытым участком.'
            if not safe.item((st.get('held') or {}).get('item')).endswith('_pickaxe'):
                return 'В руке не кирка; начатый участок не завершён.'
            if safe.xyz(pos) and safe.xyz(snap.get('edge')) and math.dist(snap['edge'], pos) > 4:
                return 'Ты отошёл от незавершённого участка; его край ещё в мире.'
        if safe.item((st.get('held') or {}).get('item')) in safe.STATIONS:
            return 'В руке станция; активный участок не завершён.'
        return ''
    return ''

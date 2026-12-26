"""Bounded corridor routing for goto: the guarantees of agent_safety.walk plus one short sidestep.

read(x, y, z) returns a block name. route() returns an int xyz standable cell within `near`
of the target or raises agent_safety.Refusal. The requested target is never replaced: a
detour is at most two cells to the side and the returned cell is always within `near`.
Reads are cached per call and capped at READS (36).
"""
from __future__ import annotations

import math

import agent_safety as safe

READS = 64          # cached budget per route(); larger detours may probe a second row
WAY_NEAR = .95      # tolerance on the lateral leg before the short return to the goal
LATERAL = (1, -1, 2, -2)
MIN_LEFT = 12       # do not start a detour leg with less budget than this


class _Probe:
    """Cached, budgeted block reader; empty or non-text answers are unknown ground."""

    __slots__ = ('_read', 'cache', 'left')

    def __init__(self, read, budget=None):
        self._read = read
        self.cache = {}
        self.left = READS if budget is None else budget

    def __call__(self, x, y, z):
        key = (x, y, z)
        if key in self.cache:
            return self.cache[key]
        if self.left <= 0:
            raise safe.Refusal('route_budget', 'Лимит чтений маршрута исчерпан.')
        self.left -= 1
        name = safe.item(self._read(x, y, z))
        if not name:
            raise safe.Refusal('unknown_ground', 'Неизвестная опора; выбери загруженный участок.')
        self.cache[key] = name
        return name


def _cells(dx, dz, steps):
    """Orthogonal cells from origin to (dx, dz); a diagonal move is split, never cut."""
    out, cx, cz = [], 0, 0
    for i in range(1, steps + 1):
        nx, nz = round(dx * i / steps), round(dz * i / steps)
        if nx != cx and nz != cz:
            out.append((nx, cz))
        out.append((nx, nz))
        cx, cz = nx, nz
    return out


def _refuse(code, detail, cell=None):
    error = safe.Refusal(code, detail)
    error.cell = cell
    return error


def _corridor(probe, start, goal, near, lower, max_step):
    """Validate one whole corridor; return the first standable cell within `near` of goal."""
    x, y, z = start
    fx, fy, fz = goal
    dx, dz = fx - x, fz - z
    steps = max(abs(dx), abs(dz))
    if not steps:
        raise _refuse('bad_step', 'Уже на этом столбце; выбери соседний уступ.')
    if math.hypot(dx, dz) > max_step:
        raise _refuse('step_limit', 'Сократи шаг до 4–6 блоков по поверхности.')
    sy = y
    sx, sz = x, z
    for ox, oz in _cells(dx, dz, steps):
        px, pz = sx + ox, sz + oz
        foot = probe(px, y, pz)
        if safe.safe_floor(foot):
            y += 1
            foot = probe(px, y, pz)
        elif foot in safe.AIR:
            below = probe(px, y - 1, pz)
            if below in safe.AIR and y > lower:
                y -= 1
                below = probe(px, y - 1, pz)
            if not safe.safe_floor(below):
                raise _refuse('unsafe_ground', 'Провал, жидкость или ненадёжный пол. Обойди по краю.', (px, pz))
        if y > sy + 2 or foot not in safe.AIR or probe(px, y + 1, pz) not in safe.AIR:
            raise _refuse('obstacle', 'Нет прохода в два блока; шаг вбок или на соседний уступ.', (px, pz))
        if math.dist((px, y, pz), goal) <= near:
            return px, y, pz
    raise _refuse('bad_step', 'Высота цели не совпадает с полом; проверь соседнюю точку.')


def _detour(probe, start, goal, blocked, near, lower, max_step):
    """Step one/two cells sideways beside the start, then approach the same goal."""
    if blocked is None or probe.left < MIN_LEFT:
        return None
    fx, fy, fz = goal
    sx, sy, sz = start
    along_x = abs(fx - sx) >= abs(fz - sz)
    for off in LATERAL:
        if probe.left < MIN_LEFT:
            return None
        # Three orthogonal legs: step beside start, travel on the side row, return to the goal.
        # This bypasses a whole row of trunks instead of cutting diagonally back into it.
        if along_x:
            way_start = (sx, sy, sz + off)
            way_end = (fx, sy, sz + off)
            step_goal = min(max_step, 2.0)
        else:
            way_start = (sx + off, sy, sz)
            way_end = (sx + off, sy, fz)
            step_goal = min(max_step, 2.0)
        try:
            step = _corridor(probe, start, way_start, .6, lower, step_goal)
            if math.dist(step, goal) <= near:
                return step
            if math.hypot(way_end[0] - step[0], way_end[2] - step[2]) > max_step:
                continue
            side = _corridor(probe, step, way_end, WAY_NEAR, lower, max_step)
            if math.dist(side, goal) <= near:
                return side
            if math.hypot(fx - side[0], fz - side[2]) > max_step:
                continue
            return _corridor(probe, side, goal, near, lower, max_step)
        except safe.Refusal:
            continue
    return None


def route(origin, target, read, *, near=.6, geared=False, max_step=12):
    """Return a standable cell near the goal, or raise safe.Refusal. Mirrors safe.walk."""
    if not safe.xyz(origin) or not safe.xyz(target) or not safe.number(near) or not .3 <= near <= 2.5:
        raise safe.Refusal('bad_step', 'Нужны координаты и near=0.3..2.5.')
    x, y, z = map(math.floor, origin)
    tx, ty, tz = target
    fx, fz = math.floor(tx), math.floor(tz)
    dx, dz = fx - x, fz - z
    if math.hypot(dx, dz) > max_step or not (-2 if geared else -1) <= ty - y <= 2:
        raise safe.Refusal('step_limit', 'Сократи шаг до 4–6 блоков по поверхности; вниз максимум 1, вверх 2.')
    lower = y - 2 if geared else max(min(y, safe.LOW_Y), y - 1)
    if ty < lower:
        raise safe.Refusal('deep_step', 'Только горизонтально или вверх к выходу.')
    if not max(abs(dx), abs(dz)):
        raise safe.Refusal('bad_step', 'Уже на этом столбце; выбери соседний уступ.')
    probe = _Probe(read)
    goal = (fx, ty, fz)
    try:
        return _corridor(probe, (x, y, z), goal, near, lower, max_step)
    except safe.Refusal as error:
        if error.code not in ('obstacle', 'unsafe_ground'):
            raise
        found = _detour(probe, (x, y, z), goal, getattr(error, 'cell', None), near, lower, max_step)
        if found is None:
            raise
        return found

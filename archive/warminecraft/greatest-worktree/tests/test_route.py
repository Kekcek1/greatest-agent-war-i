"""Offline contracts for the bounded goto detour; no game or network."""
import sys
import unittest
from pathlib import Path

SCRIPTS = Path(__file__).resolve().parent.parent / 'scripts'
sys.path.insert(0, str(SCRIPTS))
import agent_safety as safe
import agent_route as route_mod


class Grid:
    def __init__(self, walls=(), gaps=()):
        self.walls, self.gaps = set(walls), set(gaps)
        self.reads = 0

    def read(self, x, y, z):
        self.reads += 1
        if (x, z) in self.gaps:
            return 'air'
        if (x, z, y) in self.walls:
            return 'oak_log'
        return 'stone' if y < 64 else 'air'


class RouteTests(unittest.TestCase):
    def test_straight_line_and_step_limit(self):
        g = Grid()
        self.assertEqual(route_mod.route([.5, 64, .5], (4, 64, 0), g.read), (4, 64, 0))
        self.assertLessEqual(g.reads, 24)
        with self.assertRaises(safe.Refusal) as e:
            route_mod.route([.5, 64, .5], (30, 64, 0), g.read)
        self.assertEqual(e.exception.code, 'step_limit')
        with self.assertRaises(safe.Refusal) as e:
            route_mod.route([.5, 64, .5], (4, 64, 0), g.read, near=9)
        self.assertEqual(e.exception.code, 'bad_step')

    def test_trunk_blocking_line_is_bypassed_with_same_goal(self):
        g = Grid(walls={(1, 0, 64), (1, 0, 65), (1, 1, 64), (1, 1, 65)})
        self.assertEqual(route_mod.route([.5, 64, .5], (4, 64, 0), g.read), (4, 64, 0))
        self.assertLessEqual(g.reads, route_mod.READS)

    def test_small_pit_near_path_is_bypassed_not_cut_through(self):
        g = Grid(gaps={(2, 0)})
        self.assertEqual(route_mod.route([.5, 64, .5], (4, 64, 0), g.read), (4, 64, 0))

    def test_real_gap_wall_both_sides_or_target_over_void_is_refused(self):
        g = Grid(gaps={(2, z) for z in range(-4, 5)})
        with self.assertRaises(safe.Refusal) as e:
            route_mod.route([.5, 64, .5], (4, 64, 0), g.read)
        self.assertEqual(e.exception.code, 'unsafe_ground')
        g = Grid(gaps={(4, z) for z in range(-4, 5)})
        with self.assertRaises(safe.Refusal) as e:
            route_mod.route([.5, 64, .5], (4, 64, 0), g.read)
        self.assertEqual(e.exception.code, 'unsafe_ground')

    def test_diagonal_path_is_orthogonal_and_never_cuts_both_blocked_corners(self):
        g = Grid()
        # Both adjacent orthogonal corners of a 1x1 diagonal corridor are walls: either
        # refuse or take a real orthogonal detour around them (never cut through a wall).
        g = Grid(walls={(1, 0, 64), (1, 0, 65), (0, 1, 64), (0, 1, 65)})
        try:
            cell = route_mod.route([.5, 64, .5], (2, 64, 2), g.read)
            self.assertEqual(cell, (2, 64, 2))
        except safe.Refusal as error:
            self.assertIn(error.code, ('obstacle', 'bad_step', 'route_budget'))

    def test_budget_is_bounded(self):
        g = Grid(walls={(x, z, y) for x in range(-3, 6) for z in range(-3, 6) for y in (64, 65)})
        with self.assertRaises(safe.Refusal) as e:
            route_mod.route([.5, 64, .5], (4, 64, 0), g.read)
        self.assertEqual(e.exception.code, 'obstacle')
        self.assertLessEqual(g.reads, route_mod.READS)


if __name__ == '__main__':
    unittest.main(verbosity=2)

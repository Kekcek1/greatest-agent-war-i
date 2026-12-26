"""Offline tests for result parsing, urgent watch and bounded persistent turns."""
import importlib.util
import json
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / 'scripts'))
spec = importlib.util.spec_from_file_location('fast', ROOT / 'local-runtime' / 'agent-loop-fast.py')
fast = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fast)
field = fast.field


def assistant(calls):
    return {'type': 'message_end', 'message': {'role': 'assistant', 'content': [
        {'type': 'toolCall', 'name': n} for n in calls], 'usage': {'input': 10}}}


def ended(name, data, wrapper=True):
    result = {'content': [{'type': 'text', 'text': json.dumps(data)}]}
    if wrapper:
        result['structuredContent'] = {'content': result['content'],
                                       'structuredContent': data, 'isError': False}
    return {'type': 'tool_execution_end', 'toolName': 'mcp__horizon_agent11__' + name,
            'isError': False, 'result': result}


class RuntimeTests(unittest.TestCase):
    def test_screen_result_reads_nested_pi_wrapper_not_wrapper_keys(self):
        tile = {'worksite': {'kind': 'dig', 'start': [1, 63, 0], 'edge': [2, 62, 0],
                             'steps': 4, 'stone': 2}}
        meta, update = field.screen_result(ended('break', tile), 'break')
        self.assertEqual(update, {'kind': 'dig', 'start': [1, 63, 0], 'edge': [2, 62, 0],
                                  'steps': 4, 'stone': 2})
        # Direct structuredContent without visible content also works.
        raw = {'result': {'structuredContent': {'aborted': 'danger', 'worksite': tile['worksite']}}}
        meta, update = field.screen_result(raw, 'macro')
        self.assertEqual(meta, {'reason': 'danger'})
        self.assertEqual(update['edge'], [2, 62, 0])
        self.assertEqual(field.screen_result({'result': {'content': []}}, 'x'), ({}, None))

    def test_urgent_change_health_death_and_entities(self):
        before = {'hp': 20, 'threat': None}
        playing = {'screen': 'playing', 'player': {'health': 20}}
        self.assertIsNone(field.urgent_change(before, playing))
        self.assertEqual(field.urgent_change(before, {'screen': 'playing', 'player': {'health': 15}}), 'hp_drop')
        self.assertEqual(field.urgent_change(before, {'screen': 'playing', 'player': {'hurt_time': 2}}), 'hurt')
        self.assertEqual(field.urgent_change(before, {'screen': 'dead', 'player': {}}), 'dead')
        self.assertIsNone(field.urgent_change(before, {'screen': 'title', 'player': {}}))
        self.assertEqual(field.urgent_change({'hp': None, 'threat': None},
                                             {'screen': 'playing', 'player': {'health': 8}}), 'low_hp')
        self.assertIsNone(field.urgent_change({'hp': 10, 'threat': None},
                                              {'screen': 'playing', 'player': {'health': 10}}))
        mob = {'entities': [{'kind': 'mob', 'type': 'minecraft:zombie', 'distance': 5.1,
                             'health': 20, 'id': 9, 'pos': [6, 64, 0]}]}
        self.assertEqual(field.urgent_change(before, playing, mob), 'new_threat')
        self.assertEqual(field.urgent_change({'hp': 20, 'threat': ('zombie', 6)}, playing, mob), 'threat_close')
        creeper = {'entities': [{'kind': 'mob', 'type': 'minecraft:creeper', 'distance': 4.5,
                                 'health': 20, 'id': 10, 'pos': [5, 64, 0]}]}
        self.assertEqual(field.urgent_change(before, playing, creeper), 'creeper')
        far = {'entities': [{'kind': 'mob', 'type': 'minecraft:zombie', 'distance': 11,
                             'health': 20, 'id': 9, 'pos': [12, 64, 0]}]}
        self.assertIsNone(field.urgent_change(before, playing, far))

    def test_chat_cursor_shows_new_lines_once_and_survives_sliding_window(self):
        cursor = field.ChatCursor()
        msg = {'chat': ['b', 'a'], 'order': 'newest first'}
        self.assertEqual(cursor.consume(msg, 4), ['a', 'b'])
        self.assertEqual(cursor.consume(msg, 4), [])
        msg = {'chat': ['c', 'b', 'a'], 'order': 'newest first'}
        self.assertEqual(cursor.consume(msg, 4), ['c'])
        msg = {'chat': ['d', 'c', 'b'], 'order': 'newest first'}
        self.assertEqual(cursor.consume(msg, 4), ['d'])
        self.assertEqual(cursor.consume({'chat': ['d', 'c', 'b'], 'order': 'newest first'}, 4), [])
        base = {'ok': True, 'state': {'screen': 'playing', 'player': {'health': 20, 'food': 20, 'position': [0, 64, 0]}, 'time': {}}}
        chat = ['<W_Agent09> морковь?', '<W_Agent09> нужна еда', '<W_Agent09> старое']
        cursor = field.ChatCursor()
        cursor.consume({'chat': ['<W_Agent09> старое'], 'order': 'newest first'}, 4)
        snap = dict(base, messages={'chat': chat, 'order': 'newest first'})
        attach = fast.attach_new_chat
        attach(snap, cursor, 4)
        args = fast.build_parser().parse_args([])
        text = fast.summarize_snapshot(snap, args, 'peace')
        self.assertIn('чат (новые', text)
        self.assertIn('нужна еда', text)
        self.assertIn('морковь', text)
        self.assertNotIn('старое', text)
        same = dict(base, messages={'chat': chat, 'order': 'newest first'})
        attach(same, cursor, 4)
        self.assertNotIn('чат (', fast.summarize_snapshot(same, args, 'peace'))
        initial = field.ChatCursor()
        first = dict(base, messages={'chat': ['b', 'a'], 'order': 'newest first'})
        attach(first, initial, 4)
        self.assertIn('уже прочитаны локально', fast.summarize_snapshot(first, args, 'peace'))

    def test_passive_food_hunt_allowed_but_low_hp_hostile_chase_refused(self):
        guard = fast.safe.ActionGuard('Agent11')
        state = {'screen': 'playing', 'player': {'position': [.5, 64, .5], 'health': 5, 'food': 10,
                                                  'hurt_time': 0}, 'held': {'item': ''}}
        cow = {'kind': 'mob', 'type': 'minecraft:cow', 'distance': 2, 'health': 10, 'id': 7,
               'pos': [2, 64, 0]}
        zombie = dict(cow, type='minecraft:zombie')
        def read(entity):
            return lambda tool, args: state if tool == 'state' else {'entities': [entity]}
        # A passive animal is food, not a hostile chase.
        self.assertEqual(guard.check('hunt', {'id': 7}, read(cow))['id'], 7)
        with self.assertRaises(fast.safe.Refusal):
            guard.check('hunt', {'id': 7}, read(zombie))

    def _rpc(self):
        rpc = fast.RpcSession('Agent11', {}, None, [], '', None, [])
        sent = []
        rpc.send = sent.append
        return rpc, sent

    def test_round_limit_keeps_session_and_aborts_after_last_tool_round(self):
        rpc, sent = self._rpc()
        events = iter([
            assistant(['goto']), ended('goto', {'ok': True}),
            {'type': 'message_end', 'message': {'role': 'assistant', 'stopReason': 'aborted'}},
            assistant(['break']), ended('break', {'ok': True}),
            assistant(['break']), ended('break', {'ok': True}),
            {'type': 'agent_settled'},
        ])
        rpc._recv = lambda timeout: (1, next(events))
        result = rpc.run_turn('continue', 30, 3)
        self.assertEqual(result['rounds'], 3)
        self.assertEqual(len(result['tool_calls']), 3)
        self.assertTrue(result['aborted_after_round'])
        self.assertTrue(result['settled_after_abort'])
        self.assertEqual([x['type'] for x in sent], ['prompt', 'abort'])

    def test_unlimited_rounds_and_poll_interrupt(self):
        rpc, sent = self._rpc()
        events = iter([assistant(['block']), ended('block', {'ok': True}),
                       assistant(['block']), ended('block', {'ok': True}), {'type': 'agent_settled'}])
        rpc._recv = lambda timeout: (1, next(events))
        result = rpc.run_turn('continue', 30, 0)
        self.assertEqual(result['rounds'], 2)
        self.assertFalse(result['aborted_after_round'])
        self.assertEqual([x['type'] for x in sent], ['prompt'])

        rpc, sent = self._rpc()
        fired = []

        def poll():
            if not fired:
                fired.append(1)
                return 'hurt'
            return None

        def recv(timeout):
            return (1, {'type': 'agent_settled'}) if any(x['type'] == 'abort' for x in sent) else (1, None)
        rpc._recv = recv
        result = rpc.run_turn('continue', 30, 3, on_poll=poll)
        self.assertEqual(result['interrupted'], 'hurt')
        self.assertFalse(result['timed_out'])
        self.assertTrue(result['settled'])
        self.assertTrue(any(x['type'] == 'abort' for x in sent))
        self.assertEqual(fast.STOP.is_set(), False)


if __name__ == '__main__':
    unittest.main(verbosity=2)

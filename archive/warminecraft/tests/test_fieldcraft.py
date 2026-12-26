"""Isolated scenarios; no game, real project state, model or environment required."""
import importlib.util
import json
import os
import tempfile
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parent.parent
spec = importlib.util.spec_from_file_location('fast', ROOT/'local-runtime/agent-loop-fast.py')
fast = importlib.util.module_from_spec(spec)
spec.loader.exec_module(fast)
safe, field = fast.safe, fast.field


def scene(x=0, y=64, items=(), mob=None, hp=20, food=20):
    return {'ok':True, 'state':{'screen':'playing', 'player':{'position':[x+.5, y, .5], 'health':hp,
             'on_ground':True, 'hurt_time':0, 'food':food}},
            'inventory':{'counts':dict.fromkeys(items,1), 'hotbar':[{'item':k,'slot':i} for i,k in enumerate(items)]},
            'entities':{'entities':[mob] if mob else []}}


def hostile(kind):
    return {'kind':'mob','type':'minecraft:'+kind,'distance':2,'health':20,'pos':[2.5,64,.5],'id':22}


def hint(snap, name='Agent11', beds=None, phase='peace'):
    return fast.build_hint(snap,phase,fast.AGENTS[name][-1],name,beds or {},fast.build_parser().parse_args([]))


class Tactics(unittest.TestCase):
    def setUp(self):
        self.steps = []

    def run_step(self, args, timeout):
        self.steps.append(args)
        if args[0] == 'block':
            return {'ok':True, 'data':{'loaded':True, 'block':'stone' if int(args[2]) < 64 else 'air'}}
        return {'ok':True}

    def act(self, s):
        return fast.quick_action(s, field.danger(s,fast.HOSTILE_TYPES), self.run_step)

    def test_husk_weapon_before_rpc_and_no_weapon_fallback(self):
        self.assertEqual(self.act(scene(items=['stone_sword'],mob=hostile('husk'))),'attack')
        self.assertEqual(self.steps,[['select','stone_sword'],['attack','22']])
        self.steps.clear()
        self.assertEqual(self.act(scene(mob=hostile('zombie'))),'attack')
        self.assertEqual(self.steps,[['attack','22']])

    def test_retreat_away_from_creeper_or_injury_not_melee(self):
        for kind, hp in [('creeper',20),('husk',5)]:
            self.steps.clear()
            self.assertEqual(self.act(scene(items=['stone_sword','bread'], mob=hostile(kind), hp=hp)), 'retreat')
            self.assertEqual(self.steps[-1][:4], ['goto','-2','64','0'])
            self.assertNotIn('attack',[s[0] for s in self.steps])

    def test_no_automatic_attack_on_any_player_or_hidden_dead_target(self):
        for e in [hostile('player'), dict(hostile('husk'),kind='player'), dict(hostile('husk'),health=0),
                  dict(hostile('husk'),pos=[1,33,1]), dict(hostile('husk'),id=None)]:
            self.assertIsNone(self.act(scene(mob=e)))
        self.assertEqual(self.steps,[])

    def test_hotbar_food_and_station_selection(self):
        s = scene(items=['bread'], food=5)
        s['inventory']['counts']['cooked_beef'] = 20
        self.assertEqual(self.act(s), 'eat')
        self.assertEqual(self.steps,[['select','bread'],['use-item','--hold','1.7']])
        s = scene(items=['crafting_table','stone_pickaxe'])
        s['state']['held'] = {'item':'crafting_table'}
        self.assertEqual(self.act(s), 'stow_station')
        self.assertEqual(self.steps[-1],['select','stone_pickaxe'])

    def test_no_station_or_build_on_empty_ground_no_deadlock_with_enemy(self):
        s = scene(mob=dict(hostile('player'),name='Agent03'))
        for name in sorted(fast.SIX_AGENTS):
            self.assertEqual(hint(s, name), '')
        g = safe.ActionGuard('Agent10',ROOT/'missing-status-test.json')
        read = lambda k,a: s['state'] if k=='state' else s['entities']
        for material in ('oak_fence','cobblestone_wall','sand','oak_planks'):
            with self.assertRaises(safe.Refusal):
                g.check('place',{'x':1,'y':64,'z':1,'item':material}, read)
        s['entities']['entities'] = [hostile('skeleton')]
        self.assertEqual(g.check('place',{'x':1,'y':64,'z':1,'item':'cobblestone'}, read)['item'],'cobblestone')

    def test_table_fact_only_and_no_forced_spawn_site(self):
        def read(args):
            return {'nearest':[{'pos':[5,64,3]}] if args[1]=='crafting_table' else []}
        scout = field.Scout('Agent09')
        near = scene(x=2)
        scout.observe(near,{},read)
        self.assertEqual(near['table'][1], [5,64,3])
        self.assertNotIn('site_hint',near)
        self.assertNotIn('step',near)
        self.assertFalse(near['exit_needed'])
        scout.observe(near,{},lambda a: None)
        self.assertTrue(near['table_unknown'])
        scout.observe(near,{},lambda a: {'nearest':[]})
        self.assertIsNone(near['table'])

    def test_no_scripted_tech_tree_or_materials_commands(self):
        s = scene(items=['jungle_log'])
        self.assertEqual(hint(s), '')
        s = scene(items=['oak_planks','stick'])
        s['inventory']['counts'].update(oak_planks=6,stick=3)
        s['table'] = (5,[5,64,0])
        self.assertEqual(hint(s), '')
        s['table'] = (2,[2,64,0])
        self.assertEqual(hint(s), '')
        text = fast.summarize_snapshot(s, fast.build_parser().parse_args([]), 'peace')
        self.assertIn('oak_planks×6', text)
        self.assertIn('Общий верстак', text)

    def test_no_sector_directive_and_ravine_exit_flag(self):
        scout = field.Scout('Agent13')
        s = scene()
        scout.observe(s,{},lambda a:{'nearest':[]})
        scout.feedback([{'name':'macro_chop_tree','ok':False,'reason':'no_logs_found'}])
        scout.observe(s,{},lambda a:{'nearest':[]})
        self.assertNotIn('сектор', hint(s))
        self.assertFalse(s['exit_needed'])
        low = scene(y=29)
        scout.observe(low,{},lambda a:{'nearest':[]})
        self.assertTrue(low['exit_needed'])
        self.assertIn('Y55', hint(low))

    def test_work_survives_rpc_abort_failed_goto_and_combat(self):
        scout = field.Scout('Agent11')
        scout.remember(scene(),'peace')
        tile = {'kind':'dig','start':[1,63,0],'edge':[2,62,0],'steps':4,'stone':1}
        rpc = fast.RpcSession('Agent11',{},None,[],'',None,[])
        sent=[]
        rpc.send=sent.append
        events=iter([{'type':'message_end','message':{'role':'assistant','content':[
                    {'type':'text','text':'цель: каменная кирка; критерий: 3 булыжника'}, {'type':'toolCall','name':'break'}]}},
                     {'type':'tool_execution_end','toolName':'break','result':{'content':[{'text':json.dumps({'worksite':tile})}]}},
                     {'type':'agent_settled'}])
        rpc._recv=lambda timeout:(1,next(events))
        result = rpc.run_turn('offline', 0, 1)
        self.assertTrue(result['aborted_after_round'])
        self.assertNotIn('worksite',json.dumps(result['tool_calls']))
        scout.feedback(result['tool_calls'],result['updates'],result['text'])
        scout.feedback([{'name':'goto','ok':False}])
        s = scene(x=10, items=['wooden_pickaxe'])
        s['state']['held']={'item':'wooden_pickaxe'}
        scout.remember(s,'peace')
        self.assertIn('отошёл',hint(s))
        self.assertIn('каменная кирка',s['intention'])
        self.assertIn('[2, 62, 0]',s['work'])
        self.assertIn('булыжника 1',s['work'])
        s['entities']['entities']=[hostile('husk')]
        self.assertIn('attack',hint(s))
        scout.feedback([{'name':'attack','ok':True}])
        resumed = scene(items=['stone_pickaxe'])
        resumed['state']['held']={'item':'crafting_table'}
        scout.remember(resumed,'peace')
        self.assertIn('В руке не кирка',hint(resumed))
        self.assertEqual(scout.work['edge'],tile['edge'])
        scout.feedback([{'name':'collect','ok':True}],[{'end':'stone_ready'}])
        finished = scene()
        scout.remember(finished,'peace')
        self.assertNotIn('work',finished)
        self.assertIn('собран',hint(finished))

    def test_mine_site_restricts_peace_digging_to_mine_or_base(self):
        state = {'screen': 'playing', 'held': {'item': 'minecraft:wooden_pickaxe'},
                 'player': {'position': [.5, 64, .5], 'health': 20, 'food': 20, 'hurt_time': 0}}
        def read(tool, args):
            if tool == 'state':
                return state
            if tool == 'block':
                return {'loaded': True, 'block': 'minecraft:stone'}
            if tool == 'entities':
                return {'entities': []}
            if tool == 'inventory':
                return {'hotbar': [{'item': 'wooden_pickaxe'}], 'counts': {}}
            return {}
        with patch.dict(os.environ, {'AW_MINE_XZ': '10,10', 'AW_BASE_XZ': '', 'AW_SPAWN_XZ': ''}):
            guard = safe.ActionGuard('Agent11', None, 8)
            with self.assertRaises(safe.Refusal) as error:
                guard.check('break', {'x': 1, 'y': 63, 'z': 0}, read)
            self.assertEqual(error.exception.code, 'mine_site')
        with patch.dict(os.environ, {'AW_MINE_XZ': '0,0', 'AW_BASE_XZ': '', 'AW_SPAWN_XZ': ''}):
            guard = safe.ActionGuard('Agent11', None, 8)
            self.assertEqual(guard.check('break', {'x': 1, 'y': 63, 'z': 0}, read)['x'], 1)

    def test_wood_landmark_update_does_not_crash_or_replace_worksite(self):
        scout = field.Scout('Agent14')
        scout.remember(scene(), 'peace')
        tile = {'kind': 'dig', 'start': [1, 63, 0], 'edge': [2, 62, 0], 'steps': 4, 'stone': 1}
        scout.feedback([{'name': 'break', 'ok': True}], [tile])
        scout.feedback([{'name': 'macro_chop_tree', 'ok': True}], [{'wood': [4, 64, 0]}])
        snap = scene()
        scout.remember(snap, 'peace')
        self.assertEqual(scout.work['kind'], 'dig')
        self.assertIn('край [2, 62, 0]', snap['work'])

    def test_empty_chat_roleplay_quiet_and_newest_first(self):
        g=safe.ActionGuard('Agent11')
        for bad in ('/teammsg [W_14] КРИК: HP 1.7', '/teammsg Вождь SOS: hp 1.5', '/teammsg зомби лезут на свет',
                    '/teammsg Земля неустойчивая, надо ставить опору'):
            with self.assertRaises(safe.Refusal):
                g.check('chat',dict(text=bad),None)
        g.last_chat = -1000.0; g.recent_chat.clear()
        self.assertIsNotNone(g.check('chat',dict(text='/teammsg Песок и гравий падают, земля держится'),None))
        g.last_chat = -1000.0; g.recent_chat.clear()
        self.assertIsNotNone(g.check('chat',dict(text='/teammsg Нужна кирка у входа'),None))
        g.last_chat = -1000.0; g.recent_chat.clear()
        self.assertIsNotNone(g.check('chat',dict(text='/teammsg Вождь, иду к верстаку с деревом'),None))
        self.assertEqual(g.check('chat',dict(text='!craft stick 1'),None)['text'],'!craft stick 1')
        s = scene()
        s['messages']={'chat':['latest','old'],'order':'newest first'}
        a=fast.build_parser().parse_args(['--chat-limit','1'])
        text=fast.summarize_snapshot(s,a)
        self.assertIn('latest',text)
        self.assertNotIn('old',text)

    def test_threat_eliminates_extra_rpc_reads_and_inactive_status(self):
        s=scene(mob=hostile('husk'))
        def get(ctl,sock,argv,timeout):
            self.assertIn(argv[0],('state','inventory','entities'))
            return {'ok':True,'data':s[argv[0]],'ms':2}
        with patch.object(fast,'call_ctl',get):
            out=fast.fetch_game_snapshot('fake','fake',fast.build_parser().parse_args([]))
            self.assertNotIn('messages',out)
        self.assertIn('окончен',hint(s,phase='ended'))
        with tempfile.TemporaryDirectory() as temp:
            p=Path(temp)/'agents-status.json'
            p.write_text('{"bed_pos":{"wolves":false,"ravens":false}}')
            self.assertEqual(fast.load_phase(Path(temp))['bed_pos'],{})

    def test_worksite_stair_is_not_complete_after_eight_dirt_blocks(self):
        w = safe.Worksite()
        for i in range(5):
            for y in (64-i,63-i):
                cell=(i,y,1)
                w.check('dig',cell)
                w.outcome('dig',cell,True,{'picked_up':{'minecraft:dirt':1}})
        with self.assertRaises(safe.Refusal):
            w.check('dig',(1,63,3))
        self.assertEqual(w.snapshot()['edge'],(4,59,1))
        w.check('dig',(5,59,1))
        self.assertIsNone(w.outcome('dig',(5,59,1),True,{'picked_up':{'cobblestone':1}}))
        self.assertEqual(w.outcome(None,None,True,{'inventory_change':{'cobblestone':2}}),'stone_ready')

    def test_idle_wakes_only_on_hurt_and_respects_shutdown_and_errors(self):
        from unittest.mock import Mock
        stop = Mock()
        stop.is_set.return_value = False
        run = Mock(return_value={'ok':True, 'data':{'event':'hurt'}})
        self.assertTrue(fast.wait_for_danger(.5,run,stop))
        self.assertEqual(run.call_args.args[0][:3],['wait-for','event','hurt'])
        self.assertFalse(stop.wait.called)
        run.return_value={'ok':False,'kind':'connection'}
        self.assertFalse(fast.wait_for_danger(.5,run,stop))
        self.assertGreater(stop.wait.call_args.args[0],.3)
        stop.is_set.return_value=True
        self.assertFalse(fast.wait_for_danger(.5,run,stop))
        self.assertEqual(run.call_count,2)

    def test_unified_agent_prompts_and_actual_proxy_configuration(self):
        d=ROOT/'prompts_unified'
        args=fast.build_parser().parse_args([])
        sizes=[]
        for n in sorted(fast.SIX_AGENTS):
            body=fast.build_system_prompt(d,n,'Волки',fast.AGENTS[n][-1],d/'brief.md',six=True)
            self.assertIn('**'+n+'**',body)
            self.assertFalse(any(k in body for k in ('{TEAM}', '{ALLIES}', '{DEFENDER}', '{ENEMIES}')))
            sizes.append(len(body))
        print('unified chars',min(sizes),max(sizes))
        self.assertLess(max(sizes),9000)
        with tempfile.TemporaryDirectory() as td:
            for flag in (1,0):
                args.macros=flag
                project=fast.setup_agent_dir(Path(td),'Agent11',Path('fake'),Path('fake.sock'),args,Path(td))
                entry=json.loads((project/'.pi/mcp.json').read_text())['mcpServers']['horizon_agent11']
                self.assertIn('--status-file',entry['args'])
                self.assertEqual('--allow-macros' in entry['args'],bool(flag))

    def test_worker_reuses_rpc_and_carries_stair_across_movement_failure(self):
        import threading
        from unittest.mock import Mock
        s = scene(items=['wooden_pickaxe'])
        s['state']['held']={'item':'wooden_pickaxe'}
        s['screen']='playing'
        tile = {'kind':'dig','start':[1,63,0],'edge':[2,62,0],'steps':2,'stone':0}
        rpc=Mock(pid=123,turns_in_session=0,startup_ms=10)
        rpc.start.return_value=10
        rpc.run_turn.side_effect=[{'elapsed_ms': 100,'rounds':1, 'updates': [tile] if i==0 else [],
                                   'tool_calls':[{'name':n,'ms':10,'ok':i!=1}]}
                                  for i,n in enumerate(('break','goto','block'))]
        with tempfile.TemporaryDirectory() as td:
            args=fast.build_parser().parse_args(['--root',td,'--socket-dir',td,'--state-dir',td,'--ctl','fake',
                 '--turns','3','--interval','0','--agents','Agent11','--prompts6-dir',str(ROOT/'prompts_unified')])
            args.brief_six=str(ROOT/'prompts_unified/brief.md')
            args.agent_count=1
            args.name_index={'Agent11':0}
            args.keys=[]
            with patch.object(fast,'RpcSession', return_value=rpc), patch.object(fast,'fetch_game_snapshot',
                    side_effect=lambda *a:json.loads(json.dumps(s))), patch.object(fast,'call_ctl',
                    return_value={'ok':True,'data':{'nearest':[]}}):
                fast.worker('Agent11',args,threading.Event(),[])
            rpc.start.assert_called_once()
            rpc.new_session.assert_not_called()
            self.assertIn('край [2, 62, 0]',rpc.run_turn.call_args_list[-1].args[0])
            rows=[json.loads(l) for l in (Path(td)/'agent-logs/turns.jsonl').read_text().splitlines()]
            self.assertEqual([r['work'] for r in rows],[None,'dig','dig'])
            self.assertNotIn('edge',json.dumps(rows))


if __name__ == '__main__':
    unittest.main(verbosity=2)

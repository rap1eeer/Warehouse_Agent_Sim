"""持久化、任务边界、独立验证、模型接线和HTTP回归；全部不访问外部API。"""
import json
import os
import tempfile
import threading
import socket
import subprocess
import sys
import time
import unittest
import urllib.request
from pathlib import Path

os.environ['LLM_API_KEY'] = ''
os.environ['OPENAI_API_KEY'] = ''
from agent.agent import WarehouseAgent
from agent.memory import MemoryStack
from server.app import Engine, serve
from sim.world import World

def sample(i, seconds=22.0, status='done'):
    return {'id': '#'+str(i), 'req': {'A':2,'B':1}, 'shipped': {'A':2,'B':1} if status=='done' else {},
            'status':status, 'elapsed':seconds, 'tasks':[], 'started':0.0, 'station':'S1'}

class MemoryTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.path = str(Path(self.temp.name)/'memory.sqlite3')
        self.resources = []

    def tearDown(self):
        for resource in reversed(self.resources):
            resource.close()
        self.temp.cleanup()

    def memory(self, world=None, enabled=True):
        m = MemoryStack(world or World(seed=7), self.path, enabled)
        self.resources.append(m)
        return m

    def train(self, m, times=(20,22,24,23,21)):
        for i,t in enumerate(times):
            m.record_episode(sample(i,t))

    def test_live_short_view_and_no_frame_database_writes(self):
        m = self.memory()
        o=sample(1); o['shipped']={}; m.bind(o)
        o['shipped']['A']=1
        self.assertEqual(m.working(o['id'])['shipped'], {'A':1})
        before=m.store.db.total_changes
        for _ in range(10):
            m.observe(m.world, type('Orch',(),{'orders':[o]})())
        self.assertEqual(m.store.db.total_changes, before)
        self.assertEqual(len(m._frames),2)
        m.drop(o['id']); self.assertIsNone(m.working(o['id']))

    def test_persistence_restart_and_unique_run_ids(self):
        m=self.memory(); m.record_episode(sample(1))
        other=self.memory(); other.record_episode(sample(1))
        self.assertNotEqual(m.run_id,other.run_id)
        self.assertEqual(other.store.counts(other.scope_id)['episodes'],2)
        self.assertEqual(other.summary()['short_orders'],0)
        self.assertEqual(len(other.retrieve({'A':2,'B':1})),2)

    def test_duplicate_terminal_callback_is_idempotent(self):
        m=self.memory(); o=sample(1)
        m.record_episode(o); m.record_episode(o)
        self.assertEqual(m.store.counts(m.scope_id)['episodes'],1)

    def test_candidate_then_holdout_validation_and_version_history(self):
        m=self.memory(); self.train(m,(20,22,24))
        self.assertEqual(m.store.strategies(m.scope_id)[0]['status'],'candidate')
        self.assertEqual(m.context('preview', demand={'A':2,'B':1})['ultra_long_term'],[])
        m.record_episode(sample(3,23)); m.record_episode(sample(4,21))
        s=m.store.strategies(m.scope_id)[0]
        self.assertEqual(s['status'],'validated')
        self.assertEqual(s['validation']['train_count'],3)
        self.assertEqual(s['validation']['holdout_count'],2)
        self.assertLess(s['validation']['model_mae_s'],s['validation']['baseline_mae_s'])
        self.assertEqual(len(m.context('preview', demand={'A':2,'B':1})['ultra_long_term']),1)
        self.assertEqual(m.store.db.execute('SELECT COUNT(*) FROM strategies').fetchone()[0],3)

    def test_poor_prediction_is_not_activated(self):
        m=self.memory(); self.train(m,(20,22,24,89,91))
        self.assertEqual(m.store.strategies(m.scope_id)[0]['status'],'retired')
        self.assertFalse(m.context('preview', demand={'A':2,'B':1})['ultra_long_term'])

    def test_validated_experience_changes_duration_reference_without_llm(self):
        m=self.memory(); self.train(m)
        other=self.memory(); o=sample(99)
        other.bind(o)
        reference=other.working(o['id'])['duration_reference']
        self.assertEqual(reference['source'],'validated_strategy')
        self.assertEqual(reference['expected_order_s'],22.0)
        self.assertEqual(other.contexts[-1]['payload']['short_term']['duration_reference']['source'],'validated_strategy')
        other.drop(o['id']);self.assertNotIn(o['id'],other._estimates)

    def test_scope_isolation_and_runtime_inventory_does_not_change_scope(self):
        m=self.memory(); self.train(m)
        old=m.scope_id; m.world.racks[0].stock.clear()
        self.assertEqual(m.scope_id,old)
        w=World(seed=7); w.shuttles[0].speed=.5
        other=self.memory(w)
        self.assertNotEqual(other.scope_id,old)
        self.assertEqual(other.retrieve({'A':2,'B':1}),[])
        self.assertEqual(other.store.strategies(other.scope_id),[])

    def test_disabled_history_and_inspection_read_only(self):
        m=self.memory(enabled=False); self.train(m)
        self.assertFalse(Path(self.path).exists())
        self.assertEqual(m.retrieve({'A':2,'B':1}),[])
        self.assertFalse(m.context('preview', demand={'A':2,'B':1})['ultra_long_term'])
        before=m.store.db.total_changes; m.inspect(); m.inspect()
        self.assertEqual(m.store.db.total_changes,before)

    def test_diagnosis_is_not_verified_fact_and_interruption_not_training(self):
        m=self.memory(); o=sample(1,status='failed')
        o['_diagnosis']={'cause':'device_stuck','action':'replan'}
        o['_memory_repairs']=[{'action':'replan','reason':'test'}]
        m.record_episode(o)
        e=m.store.episodes(m.scope_id)[0]
        self.assertEqual(e['diagnosis']['cause'],'device_stuck')
        self.assertEqual(e['confirmed_cause'],'')
        self.assertEqual(e['repairs'][0]['action'],'replan')
        for i in range(2,8): m.record_episode(sample(i,status='interrupted'))
        self.assertEqual(m.store.strategies(m.scope_id),[])

    def test_real_order_completion_and_reset_retains_history(self):
        e=Engine(self.path); self.resources.append(e)
        self.assertFalse(e.command('hello')['ok'])
        self.assertFalse(e.command('取 99 件 SKU-A')['ok'])
        self.assertFalse(e.command('取 2 件 SKU-Z')['ok'])
        self.assertFalse(e.orch.queue)
        e.command('取 2 件 SKU-A 和 1 件 SKU-B'); e.warp(180)
        self.assertEqual(e.orch.stats['done'],1)
        self.assertEqual(e.memory()['summary']['short_orders'],0)
        episode=e.memory()['long_term']['episodes'][0]
        self.assertEqual(episode['shipped'],{'A':2,'B':1})
        self.assertEqual(episode['delivery_trips'],1)
        old_run=e.agent.memory.run_id; e.reset()
        self.assertNotEqual(e.agent.memory.run_id,old_run)
        self.assertEqual(e.memory()['summary']['long_episodes'],1)

    def test_reset_archives_unfinished_orders(self):
        e=Engine(self.path); self.resources.append(e)
        e.command('取 2 件 SKU-A'); e.reset()
        self.assertEqual(e.memory()['long_term']['episodes'][0]['status'],'interrupted')

    def test_queued_parallel_orders_complete(self):
        e=Engine(self.path);self.resources.append(e)
        for text in ('取 5 件 SKU-A、5 件 SKU-B、4 件 SKU-C、3 件 SKU-D、3 件 SKU-E',
                     '取 4 件 SKU-A、3 件 SKU-B、4 件 SKU-C、2 件 SKU-D',
                     '取 2 件 SKU-A 和 1 件 SKU-B'):
            self.assertTrue(e.command(text)['ok'])
        self.assertEqual(len(e.orch.queue),1)
        self.assertFalse(e.command('hello')['ok'])
        self.assertEqual(len(e.orch.queue),1)
        e.warp(600)
        self.assertEqual(e.orch.stats['done'],3)
        self.assertEqual(e.orch.stats['items'],36)
        self.assertEqual(e.memory()['summary']['long_episodes'],3)

    def test_real_shortage_evidence_and_goods_in_transit(self):
        e=Engine(self.path);self.resources.append(e)
        e.command('取 2 件 SKU-E')
        for r in e.world.racks: r.stock['E']=0
        e.warp(320)
        row=e.memory()['long_term']['episodes'][0]
        self.assertEqual(row['status'],'failed')
        self.assertEqual(row['confirmed_cause'],'stock_shortage')
        self.assertEqual(row['evidence']['physical_stock_including_transit']['E'],0)
        m=self.memory();o=sample(44,status='failed')
        for r in m.world.racks: r.stock.clear()
        m.world.shuttles[0].load={'A':2,'B':1}
        m.record_episode(o)
        self.assertEqual(m.store.episodes(m.scope_id)[0]['confirmed_cause'],'')

    def test_actual_cli_restart_and_no_llm_disables_fallback_key(self):
        opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
        for iteration in range(2):
            with socket.socket() as sock:
                sock.bind(('127.0.0.1',0));port=sock.getsockname()[1]
            env=os.environ.copy();env['WAREHOUSE_WEB_CODE']='local-test-identity';env['OPENAI_API_KEY']='test-placeholder-not-a-real-key';env['PYTHONUTF8']='1'
            p=subprocess.Popen([sys.executable,'-u','run.py','--no-llm','--no-open','--port',str(port),'--memory-db',self.path],
                               env=env,stdout=subprocess.PIPE,stderr=subprocess.STDOUT)
            try:
                base='http://127.0.0.1:'+str(port)
                for attempt in range(50):
                    try:
                        with opener.open(base+'/api/state',timeout=.3) as r: state=json.load(r)
                        break
                    except OSError:
                        if p.poll() is not None: self.fail(p.stdout.read().decode('utf-8',errors='replace'))
                        time.sleep(.05)
                else: self.fail('CLI服务未启动')
                self.assertEqual(state['llm'],'规则解析')
                opener.addheaders = [('Authorization', 'Bearer '+env['WAREHOUSE_WEB_CODE'])]
                if iteration==0:
                    req=urllib.request.Request(base+'/api/command',data=json.dumps({'text':'取 2 件 SKU-A'}).encode(),headers={'Content-Type':'application/json'})
                    opener.open(req,timeout=5).close();opener.open(base+'/api/warp?seconds=180',timeout=5).close()
                with opener.open(base+'/api/memory',timeout=5) as r: memory=json.load(r)
                self.assertEqual(memory['summary']['long_episodes'],1)
            finally:
                p.terminate();p.communicate(timeout=5)

    def test_http_endpoints_and_independent_servers(self):
        a=serve(0,db_path=self.path)
        b=serve(0,db_path=':memory:')
        threads=[]
        try:
            for server in (a,b):
                t=threading.Thread(target=server.serve_forever,daemon=True);t.start();threads.append(t)
            opener=urllib.request.build_opener(urllib.request.ProxyHandler({}))
            opener.addheaders = [('Authorization', 'Bearer '+a.console.code)]
            base='http://127.0.0.1:'+str(a.server_address[1])
            for route in ('/','/memory','/memory.js','/api/memory','/experiments','/experiments.js','/api/experiments','/experiment-report/real_api_round2'):
                with opener.open(base+route,timeout=5) as r: self.assertEqual(r.status,200)
            req=urllib.request.Request(base+'/api/command',data=json.dumps({'text':'取 2 件 SKU-A'}).encode(),headers={'Content-Type':'application/json'})
            opener.open(req,timeout=5).close()
            opener.open(base+'/api/warp?seconds=180',timeout=10).close()
            with opener.open(base+'/api/memory',timeout=5) as r: data=json.load(r)
            self.assertEqual(data['summary']['long_episodes'],1)
            self.assertEqual(b.engine.memory()['summary']['long_episodes'],0)
        finally:
            for server in (a,b): server.shutdown();server.server_close();server.engine.close()

    def test_fake_llm_receives_actual_memory_in_messages(self):
        m=self.memory();self.train(m)
        class FakeLLM:
            enabled=True
            model='test-stub'
            def __init__(self):
                self.calls=[]
                self.rank_ready=threading.Event()
            def json_chat(self,messages,**kwargs):
                self.calls.append(messages)
                if kwargs.get('tag') == 'rank':
                    self.rank_ready.set()
                    return {'weights':{'#001':1.2},'defer':[],'reason':'test'}
                return {'items':[{'sku':'A','qty':2},{'sku':'B','qty':1}],'priority':'normal','note':''}
        llm=FakeLLM(); a=WarehouseAgent(World(seed=7),llm,self.path)
        try:
            result=a.orch.submit('取 2 件 SKU-A 和 1 件 SKU-B')
            self.assertTrue(result['ok'])
            parsed=json.loads(llm.calls[0][-1]['content'])
            self.assertIn('记忆上下文',parsed)
            # D1只带规则；D2/D3通过相同context装配器按订单带历史与策略。
            ctx=a.memory.context('rank',a.orch.orders[0],delivery='prepared')
            from agent.prompts import rank_messages, fault_messages
            payload=json.loads(rank_messages({'memory_context':ctx})[-1]['content'])
            self.assertEqual(len(payload['memory_context']['ultra_long_term']),1)
            self.assertEqual(len(payload['memory_context']['long_term']['related_episodes']),3)
            self.assertIn('memory_context',json.loads(fault_messages({'memory_context':ctx},[])[-1]['content']))
            for shuttle in a.world.shuttles[1:]: shuttle.phase='loading'
            meta=[{'task_id':'T'+str(i),'order':'#001','rack':'R01','items':{'A':1},'dist':10,'fills_gap':True} for i in range(4)]
            a.dispatch_advice(meta,a.orch)
            self.assertTrue(llm.rank_ready.wait(2))
            actual=json.loads(llm.calls[-1][-1]['content'])
            self.assertEqual(len(actual['memory_context'][0]['ultra_long_term']),1)
            self.assertEqual(a.memory.contexts[-1]['delivery'],'queued_for_llm')
        finally: a.shutdown()

    def test_low_confidence_abort_requires_consecutive_same_cause(self):
        a=WarehouseAgent(World(seed=7),db_path=self.path)
        a.orch.submit('取 2 件 SKU-A')
        class AdvisorStub:
            causes=iter(['stock_shortage','device_stuck','stock_shortage','stock_shortage'])
            def take_fault(self,*args):
                return {'cause':next(self.causes),'action':'abort','reason':'test','confidence':.5}
            def stop(self): pass
        a.advisor=AdvisorStub()
        try:
            o=a.orch.orders[0]
            actions=[a.diagnose(o,a.orch)['action'] for _ in range(4)]
            self.assertEqual(actions,['replan','replan','replan','abort'])
        finally: a.shutdown()

if __name__=='__main__': unittest.main()

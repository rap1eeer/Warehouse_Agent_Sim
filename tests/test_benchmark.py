import tempfile
import json
import unittest
from pathlib import Path
from unittest.mock import patch
from agent.llm import LLMClient, LLMError
from agent.agent import WarehouseAgent
from sim.world import World
from scripts.benchmark import Budget, ExperimentClient, aggregate, run_case, report
from scripts.analyze_benchmark import analyze
from server.app import experiment_reports

class Response:
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def read(self): return b'{"model":"server-model","choices":[{"message":{"content":"OK"}}],"usage":{"prompt_tokens":3,"completion_tokens":1}}'

class BenchmarkTests(unittest.TestCase):
    def test_normal_transit_does_not_trigger_diagnosis(self):
        class FakeLLM:
            enabled=True
            model='test'
            timeout=1
            def __init__(self): self.tags=[]
            def json_chat(self,messages,**kwargs):
                self.tags.append(kwargs.get('tag'))
                return {'items':[{'sku':'A','qty':2},{'sku':'B','qty':1}],'priority':'normal','note':''}
        llm=FakeLLM()
        a=WarehouseAgent(World(seed=7),llm,':memory:')
        try:
            a.orch.submit('取 2 件 SKU-A 和 1 件 SKU-B')
            from scripts.benchmark import pump
            pump(a,{})
            self.assertEqual(a.orch.stats['done'],1)
            self.assertEqual(llm.tags,['parse'])
        finally: a.shutdown()

    def test_api_budget_and_cache_accounting(self):
        budget=Budget(1)
        c=ExperimentClient(budget,key='test-placeholder')
        messages=[{'role':'user','content':'hello'}]
        with patch('urllib.request.urlopen',return_value=Response()) as call:
            self.assertEqual(c.chat(messages),'OK')
            self.assertEqual(c.chat(messages),'OK')
            with self.assertRaises(LLMError): c.chat(messages,use_cache=False)
        self.assertEqual(call.call_count,1)
        self.assertEqual(c.stats.attempts,1)
        self.assertEqual(c.stats.cache_hits,1)
        self.assertEqual(c.stats.last_model,'server-model')
        self.assertEqual(c.request_log[0]['usage']['prompt_tokens'],3)
        self.assertNotIn('Authorization',str(c.request_log))

    def test_offline_case_metrics_and_report(self):
        with tempfile.TemporaryDirectory() as folder:
            row,detail=run_case(7,'simple','rule',Path(folder)/'unused.sqlite3')
            self.assertTrue(row['full_success'])
            self.assertEqual(row['delivered_items'],3)
            self.assertEqual(row['api_attempts'],0)
            self.assertEqual(len(detail['orders']),1)
            report(Path(folder),{'protocol':'barrier','complete':True,'cases':['simple'],'seeds':[7]},[row])
            self.assertTrue((Path(folder)/'report.html').is_file())
            self.assertEqual(aggregate([row])[0]['full_success_rate'],1)
            (Path(folder)/'7_simple_rule.json').write_text(json.dumps(detail),encoding='utf-8')
            training=WarehouseAgent(World(seed=7),db_path=Path(folder)/'train_seed7.sqlite3')
            training.shutdown()
            analysis=analyze(Path(folder))
            self.assertEqual(analysis['memory_audit']['violations'],[])
            self.assertGreater(analysis['groups'][0]['estimate_mae_s'],50)

    def test_experiment_index_ignores_incomplete_json(self):
        with tempfile.TemporaryDirectory() as directory:
            root=Path(directory);(root/'good').mkdir();(root/'pending').mkdir()
            (root/'good'/'results.json').write_text(json.dumps({'metadata':{'complete':True},'aggregate':[], 'runs':[]}),encoding='utf-8')
            (root/'pending'/'results.json').write_text('{',encoding='utf-8')
            found=experiment_reports(root)
            self.assertEqual([r['id'] for r in found],['good'])
            self.assertEqual(found[0]['report_url'],'/experiment-report/good')

if __name__=='__main__': unittest.main()

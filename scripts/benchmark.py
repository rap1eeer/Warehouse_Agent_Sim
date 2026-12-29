"""真实API三组对照。训练数据库与每个评估隔离；固定仿真步长，等待异步决策完成。
例：python scripts/benchmark.py --seeds 7 11 --max-api-requests 80
输出JSON/CSV/HTML报告和原始请求轨迹，不保存鉴权头、API Key。
"""
from __future__ import annotations
import argparse
import csv
import html
import hashlib
import json
import sqlite3
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

ROOT=Path(__file__).resolve().parents[1]
sys.path.insert(0,str(ROOT))
from agent.agent import WarehouseAgent
from agent.config import load_env, llm_config
from agent.llm import LLMClient, LLMError
from sim.world import World

CASES={
 'simple': {'commands':['取 2 件 SKU-A 和 1 件 SKU-B 送到出库口'], 'expected':[{'A':2,'B':1}]},
 'contention': {'commands':['取 5 件 SKU-A、5 件 SKU-B、4 件 SKU-C、3 件 SKU-D、3 件 SKU-E 送到出库口',
                            '尽快取 4 件 SKU-A、3 件 SKU-B、4 件 SKU-C、2 件 SKU-D 送到出库口'],
                'expected':[{'A':5,'B':5,'C':4,'D':3,'E':3},{'A':4,'B':3,'C':4,'D':2}]},
 'stock_loss': {'commands':['取 2 件 SKU-A、4 件 SKU-B、4 件 SKU-C 送到出库口'],
                'expected':[{'A':2,'B':4,'C':4}], 'fault_s':3.0},
}
VARIANTS=('rule','llm_no_memory','llm_memory')

class Budget:
    def __init__(self, maximum): self.maximum=maximum; self.used=0; self.denied=0; self.lock=threading.Lock()
    def take(self):
        with self.lock:
            if self.used >= self.maximum:
                self.denied+=1
                raise LLMError('实验HTTP请求上限已到，停止新增调用')
            self.used+=1

class ExperimentClient(LLMClient):
    def __init__(self,budget,**kwargs):
        super().__init__(retries=0,**kwargs)
        self.budget=budget
    def before_request(self,tag): self.budget.take()

def write_json(path,value):
    path.write_text(json.dumps(value,ensure_ascii=False,indent=2,allow_nan=False),encoding='utf-8')

def pump(agent,case,barrier=True,limit=330,speed=None):
    injected=False; removed=0
    start=time.monotonic()
    while agent.world.time < limit and agent.orch.orders:
        if hasattr(agent.llm,'budget') and agent.llm.budget.denied:
            raise RuntimeError('本次运行触及请求上限，中止并标记无效')
        if not injected and 'fault_s' in case and agent.world.time >= case['fault_s']:
            removed=sum(r.stock.pop('C',0) for r in agent.world.racks)
            injected=True
        agent.world.step(1/60)
        agent.orch.tick()
        if barrier and agent.advisor and not agent.advisor.wait_idle(agent.llm.timeout+3):
            raise RuntimeError('异步模型请求未在屏障期限内结束')
        if speed:
            delay=agent.world.time/speed-(time.monotonic()-start)
            if delay>0: time.sleep(min(delay,.02))
    return {'injected':injected,'removed_C':removed}

def train_database(path,seed,cases):
    # 所有训练结果来自评估之前的独立纯规则运行；不会用本轮测试结果训练下一组。
    started=time.monotonic()
    for name in cases:
        case=CASES[name]
        for _ in range(5):
            a=WarehouseAgent(World(seed=seed),db_path=path)
            try:
                for cmd in case['commands']: a.orch.submit(cmd)
                pump(a,{'commands':case['commands']},barrier=False)
            finally: a.shutdown()
        if 'fault_s' in case:
            for _ in range(2):
                a=WarehouseAgent(World(seed=seed),db_path=path)
                try:
                    for cmd in case['commands']: a.orch.submit(cmd)
                    pump(a,{**case,'fault_s':5.0},barrier=False)
                finally: a.shutdown()
    return round(time.monotonic()-started,3)

def copy_database(source,target):
    src=sqlite3.connect(source.resolve().as_uri()+'?mode=ro',uri=True)
    dst=sqlite3.connect(target)
    try: src.backup(dst)
    finally: src.close();dst.close()

def run_case(seed,name,variant,path,client=None,protocol='barrier',speed=4):
    case=CASES[name]
    started=time.monotonic()
    agent=WarehouseAgent(World(seed=seed),client,path,memory_enabled=variant=='llm_memory')
    run_id=agent.memory.run_id
    before=agent.memory.store.counts(agent.memory.scope_id)['episodes']
    orders=[]; submission=[]; failure=''
    try:
        for cmd in case['commands']:
            result=agent.orch.submit(cmd)
            submission.append({'ok':result.get('ok',False),'error':result.get('error')})
            if result.get('order') is not None: orders.append(result['order'])
        fault=pump(agent,case,barrier=protocol=='barrier',speed=speed if protocol=='paced' else None)
        if agent.advisor and not agent.advisor.wait_idle(agent.llm.timeout+3):
            raise RuntimeError('收尾时模型请求未结束，结果不完整')
    except Exception as e:
        failure=type(e).__name__+': '+str(e)
        fault={}
    sim_s=agent.world.time
    stats=dict(agent.orch.stats)
    advisor=agent.advisor.info()['stats'] if agent.advisor else {}
    decisions=list(agent.decisions)
    contexts=list(agent.memory.contexts)
    initial_after=agent.memory.store.counts(agent.memory.scope_id)['episodes']
    completed_before_shutdown={o['id']:o['status'] for o in orders}
    agent.shutdown('实验达到上限或正常结束：未完成记录归档')
    parse_correct=len(orders)==len(case['expected']) and all(o['req']==req for o,req in zip(orders,case['expected']))
    requested=sum(sum(d.values()) for d in case['expected'])
    delivered=sum(min(o.get('shipped',{}).get(k,0),n) for o,d in zip(orders,case['expected']) for k,n in d.items())
    llm=client.stats.as_dict() if client else {'attempts':0,'calls':0,'failures':0,'total_tokens':0,'prompt_tokens':0,'completion_tokens':0,'cache_hits':0,'latency':0}
    row={'seed':seed,'case':name,'variant':variant,'run_id':run_id,'parse_correct':parse_correct,
         'full_success':bool(parse_correct and all(completed_before_shutdown[o['id']]=='done' for o in orders)),
         'delivery_ratio':round(delivered/requested,4),'delivered_items':delivered,'requested_items':requested,
         'sim_seconds':round(sim_s,3),'wall_seconds':round(time.monotonic()-started,3),
         'done':stats['done'],'failed':stats['failed'],'partial':stats['partial'],'repairs':stats['repaired'],
         'api_attempts':llm['attempts'],'api_successful':llm['calls'],'api_failures':llm['failures'],
         'input_tokens':llm['prompt_tokens'],'output_tokens':llm['completion_tokens'],'total_tokens':llm['total_tokens'],
         'cache_hits':llm['cache_hits'],'returned_model':llm.get('last_model',''),
         'rank_used':advisor.get('rank_used',0),'fault_used':advisor.get('fault_used',0),
         'stale_suggestions':advisor.get('dropped_stale',0),'history_before':before,
         'evaluation_rows_added':initial_after-before,'error':failure,'api_last_error':llm.get('last_error','')}
    details={'summary':row,'submissions':submission,'fault':fault,'orders':orders,'decisions':decisions,
             'advisor':advisor,'contexts':contexts,'llm_stats':llm,'requests':list(client.request_log) if client else []}
    return row,details

def aggregate(rows):
    result=[]
    for name in CASES:
        for variant in VARIANTS:
            group=[r for r in rows if r['case']==name and r['variant']==variant]
            if not group: continue
            mean=lambda key:round(sum(r[key] for r in group)/len(group),4)
            result.append({'case':name,'variant':variant,'n':len(group),'full_success_rate':mean('full_success'),
                           'delivery_ratio':mean('delivery_ratio'),'sim_seconds':mean('sim_seconds'),
                           'wall_seconds':mean('wall_seconds'),'api_attempts':sum(r['api_attempts'] for r in group),
                           'tokens':sum(r['total_tokens'] for r in group),'rank_used':sum(r['rank_used'] for r in group),
                           'fault_used':sum(r['fault_used'] for r in group),
                           'api_failures':sum(r['api_failures'] for r in group),
                           'valid_runs':sum(not r['error'] and not r['api_last_error'] for r in group)})
    return result

def report(output,metadata,rows):
    summary=aggregate(rows)
    write_json(output/'results.json',{'metadata':metadata,'runs':rows,'aggregate':summary})
    with (output/'results.csv').open('w',encoding='utf-8-sig',newline='') as f:
        writer=csv.DictWriter(f,fieldnames=list(rows[0]) if rows else ['case']);writer.writeheader();writer.writerows(rows)
    columns=['case','variant','n','full_success_rate','delivery_ratio','sim_seconds','wall_seconds','api_attempts','tokens','rank_used','fault_used','valid_runs']
    table='<tr>'+''.join('<th>'+html.escape(k)+'</th>' for k in columns)+'</tr>'
    table+=''.join('<tr>'+''.join('<td>'+html.escape(str(r[k]))+'</td>' for k in columns)+'</tr>' for r in summary)
    protocol_note=('按真实异步节奏运行，仿真速度为'+str(metadata.get('simulation_speed',4))+'倍；等待模型时仿真继续推进。'
                   if metadata.get('protocol')=='paced' else
                   '固定1/60秒步长，异步请求使用决策屏障：等待模型时暂停仿真时钟，真实等待计入wall_seconds。')
    page='''<!doctype html><html lang="zh-CN"><meta charset="utf-8"><title>真实API与记忆对照实验</title>
    <style>body{font:15px/1.7 system-ui;margin:30px;color:#173047}table{border-collapse:collapse;font-size:13px}td,th{padding:8px;border:1px solid #cdd7df}th{background:#e7f2f7}pre{white-space:pre-wrap;background:#f3f6f8;padding:15px}</style>
    <h1>真实API与记忆对照实验</h1><p>三组：纯规则、模型无历史记忆、模型加历史/经验。完整成功率与部分交付率分开统计。</p>
    <p>'''+html.escape(protocol_note)+''' 仿真秒与真实秒不同，不能把仿真秒直接作为真实运行耗时。</p>
    <p>每个seed有独立训练库；评估各用副本，不交叉读取评估结果。候选经验只用先前三单训练、后续至少两单验证。
    该首轮是小样本、同环境重复故障实验，不证明跨环境泛化或因果显著性。训练生成费用未计入在线调用，训练时间另列。</p>
    <p>原始请求和模型回复见同目录的逐次JSON，不含API Key与鉴权头。tokens为服务返回用量，未换算货币。</p><table>'''+table+'</table><h2>协议和配置</h2><pre>'+html.escape(json.dumps(metadata,ensure_ascii=False,indent=2))+'</pre></html>'
    (output/'report.html').write_text(page,encoding='utf-8')

def main():
    ap=argparse.ArgumentParser()
    ap.add_argument('--seeds',nargs='+',type=int,default=[7,11])
    ap.add_argument('--cases',nargs='+',choices=list(CASES),default=list(CASES))
    ap.add_argument('--max-api-requests',type=int,default=80)
    ap.add_argument('--timeout',type=float,default=20)
    ap.add_argument('--protocol',choices=['barrier','paced'],default='barrier')
    ap.add_argument('--speed',type=float,default=4)
    ap.add_argument('--output',type=Path)
    args=ap.parse_args()
    if args.speed<=0 or args.speed>8: ap.error('--speed需要在0到8之间')
    load_env();cfg=llm_config()
    if not cfg['key']: raise SystemExit('请先在.env填写API Key；本实验不会自动退回规则冒充模型结果。')
    output=args.output or ROOT/'data'/'experiments'/datetime.now().strftime('%Y%m%d_%H%M%S')
    output.mkdir(parents=True,exist_ok=False)
    budget=Budget(args.max_api_requests)
    metadata={'started_at':datetime.now(timezone.utc).isoformat(),'base':cfg['base'],'requested_model':cfg['model'],
              'seeds':args.seeds,'cases':args.cases,'max_api_requests':args.max_api_requests,
              'protocol':args.protocol,'simulation_speed':args.speed if args.protocol=='paced' else None,
              'training_wall_seconds':{},'api_key_saved':False,
              'baseline_order_estimate_s':90,'temperature':0,'retries':0}
    metadata['source_sha256']={str(p):hashlib.sha256((ROOT/p).read_bytes()).hexdigest()
                               for p in (Path('agent/agent.py'),Path('agent/memory.py'),Path('agent/orchestrator.py'),
                                         Path('agent/llm.py'),Path('scripts/benchmark.py'))}
    rows=[]
    try:
        for index,seed in enumerate(args.seeds):
            train=output/f'train_seed{seed}.sqlite3'
            metadata['training_wall_seconds'][str(seed)]=train_database(train,seed,args.cases)
            print('TRAIN',seed,'seconds',metadata['training_wall_seconds'][str(seed)],flush=True)
            variants=VARIANTS if index%2==0 else ('rule','llm_memory','llm_no_memory')
            for name in args.cases:
                for variant in variants:
                    if variant!='rule' and budget.used>=budget.maximum:
                        raise RuntimeError('真实请求预算用完；已保存此前结果，不把缺失组当作成功。')
                    path=output/f'{seed}_{name}_{variant}.sqlite3'
                    if variant=='llm_memory': copy_database(train,path)
                    client=None if variant=='rule' else ExperimentClient(budget,timeout=args.timeout)
                    row,detail=run_case(seed,name,variant,path,client,args.protocol,args.speed)
                    rows.append(row);write_json(output/f'{seed}_{name}_{variant}.json',detail)
                    metadata['requests_used']=budget.used
                    report(output,metadata,rows)
                    print('RESULT',json.dumps(row,ensure_ascii=False),flush=True)
                    if row['error'] or row['api_failures']:
                        raise RuntimeError('模型/协议运行异常，停止继续消耗API；详情见逐次JSON。')
    except Exception as e:
        metadata['stopped_reason']=str(e)
        print('STOP',str(e),flush=True)
    finally:
        metadata['requests_used']=budget.used
        metadata['finished_at']=datetime.now(timezone.utc).isoformat()
        metadata['complete']=len(rows)==len(args.seeds)*len(args.cases)*3 and not metadata.get('stopped_reason')
        report(output,metadata,rows)
        print('REPORT',output/'report.html',flush=True)
    if not metadata['complete']: raise SystemExit(2)

if __name__=='__main__': main()

"""不调用API的完整三级记忆演示；每次生成独立数据库，不污染正常演示历史。"""
from __future__ import annotations
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from agent.agent import WarehouseAgent
from sim.world import World

def complete_order(agent):
    result = agent.orch.submit('取 2 件 SKU-A 和 1 件 SKU-B 送到出库口')
    if not result.get('ok'):
        raise RuntimeError(result)
    for _ in range(60 * 301):
        agent.world.step(1/60)
        agent.orch.tick()
        if not agent.orch.orders:
            break
    if agent.orch.stats['done'] != 1:
        raise RuntimeError('演示订单未成功完成')

def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--db', default=str(ROOT/'data'/('demo_'+datetime.now().strftime('%Y%m%d_%H%M%S_%f')+'.sqlite3')))
    args = ap.parse_args()
    print('数据库:', args.db)
    for i in range(5):
        a = WarehouseAgent(World(seed=7), db_path=args.db)
        complete_order(a)
        print(f'第{i+1}次独立运行:', json.dumps(a.memory.summary(), ensure_ascii=False))
        a.shutdown()
    a = WarehouseAgent(World(seed=7), db_path=args.db)
    context = a.memory.context('preview', demand={'A':2,'B':1})
    print('重启后的检索：历史', len(context['long_term']['related_episodes']),
          '，已验证经验', len(context['ultra_long_term']))
    for strategy in a.memory.store.strategies(a.memory.scope_id):
        print('验证结果:', json.dumps(strategy, ensure_ascii=False, indent=2))
    a.shutdown()
    print('网页查看：python run.py --no-llm --memory-db "'+str(args.db)+'"，然后打开 /memory')

if __name__ == '__main__':
    main()

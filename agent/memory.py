"""三级记忆：短时在RAM；事实在SQLite；经验经独立订单验证后跨任务复用。
World/Orchestrator是业务状态的唯一来源；读取时生成工作视图。无断点恢复功能。
"""
from __future__ import annotations
import hashlib
from collections import deque
from uuid import uuid4
from sim import world as config
from .storage import MemoryStore, dumps

class MemoryStack:
    def __init__(self, world, db_path=None, enabled=True):
        self.world = world
        self.enabled = enabled
        self.store = MemoryStore(db_path if enabled else ':memory:')
        self.run_id = str(uuid4())
        self._orders = {}
        self._estimates = {}
        self._frames = deque(maxlen=2)
        self.contexts = deque(maxlen=12)
        self.flow = deque(maxlen=40)
        facts = {
            'rules': {'skus': list(config.SKUS), 'bin_capacity': config.BIN_CAPACITY,
                      'tote_capacity': config.TOTE_CAPACITY, 'single_order_max_items': 30},
            'layout': {'racks': [{'id': r.id, 'rect': [r.x,r.y,r.w,r.h], 'port': r.port} for r in world.racks],
                       'stations': [{'id': s.id, 'bays': s.bays, 'bin_pos': s.bin_pos} for s in world.stations],
                       'dock': world.dock},
            'equipment': {'shuttles': [s.speed for s in world.shuttles],
                          'humanoids': [h.speed for h in world.humanoids], 'arms': len(world.arms),
                          'arm_pick_time': config.ARM_PICK_TIME, 'load_time': config.LOAD_TIME,
                          'unload_time': config.UNLOAD_TIME, 'bin_pick_time': config.BIN_PICK_TIME,
                          'deliver_time': config.DELIVER_TIME},
            'initial_stock': {r.id: dict(r.stock) for r in world.racks},
            'navigation': {'cell': world.nav.cell, 'blocked': world.nav.blocked},
            'schema': 'warehouse-memory-v1',
        }
        self.scope_id = hashlib.sha256(dumps(facts).encode()).hexdigest()[:20]
        self.store.save_knowledge(self.run_id, self.scope_id, facts)
        self._summary = self.store.counts(self.scope_id)
        self.emit('启动', 'SQLite加载当前版本的事实和历史；短时记忆重新建立')

    def emit(self, kind, text):
        self.flow.append({'time': round(self.world.time, 2), 'kind': kind, 'text': text})

    def observe(self, world, orch):
        frame = {'t': round(world.time, 2), 'bins': {s.id: dict(s.bin_items) for s in world.stations},
                 'phases': {s.id: s.phase for s in world.shuttles},
                 'shipped': {o['id']: dict(o.get('shipped', {})) for o in orch.orders}}
        self._frames.append(frame)
        return frame

    def delta(self):
        if len(self._frames) < 2:
            return {}
        a, b = self._frames
        return {k: b[k] for k in ('bins','phases','shipped') if a[k] != b[k]}

    def bind(self, order):
        self._orders[order['id']] = order
        order.setdefault('_memory_repairs', [])
        order.setdefault('_trip_samples', [])
        self.emit('短时写入', order['id'] + ' → RAM中的订单引用；不复制业务库存')
        self.context('preview', order)

    def touch(self, order):
        self._orders[order['id']] = order  # 同一个对象，进度变化无需逐帧复制

    def working(self, order_id):
        o = self._orders.get(order_id)
        if o is None:
            return None
        return {'id': o['id'], 'station': o['station'], 'demand': dict(o['req']),
                'duration_reference': self._estimates.get(order_id, {'source':'cold_start','expected_order_s':90.0}),
                'shipped': dict(o.get('shipped', {})),
                'remaining': {k: max(0,n-o.get('shipped',{}).get(k,0)) for k,n in o['req'].items()},
                'tasks': [{'rack': t['rack'], 'items': dict(t['items']), 'shuttle': t['shuttle']}
                          for t in o['tasks']][:30],
                'repairs': list(o.get('_memory_repairs', []))[-5:]}

    def note_repair(self, order_id, action, reason, t):
        o = self._orders.get(order_id)
        if o is not None:
            o['_memory_repairs'].append({'t': round(t,2), 'action': action, 'reason': reason[:200]})

    def drop(self, order_id):
        self._orders.pop(order_id, None)
        self._estimates.pop(order_id, None)
        self.emit('短时释放', order_id + ' → 删除任务引用；数据库历史保留')

    def outcome_evidence(self, order):
        """在清工位前取证，包含在途货物；仅看货架会误把运输中的货判断为缺货。"""
        remaining = {k:max(0,n-order.get('shipped',{}).get(k,0)) for k,n in order['req'].items()}
        stock = self.facts(self.world)['sku_total']
        for station in self.world.stations:
            for items in (station.totes, station.bin_items):
                for k,n in items.items(): stock[k] = stock.get(k,0)+n
        for items in [s.load or {} for s in self.world.shuttles] + [h.carrying or {} for h in self.world.humanoids]:
            for k,n in items.items(): stock[k] = stock.get(k,0)+n
        return {'sim_time':round(self.world.time,3), 'remaining':remaining, 'physical_stock_including_transit':stock}

    def record_episode(self, order):
        order.setdefault('_outcome_evidence', self.outcome_evidence(order))
        evidence=order['_outcome_evidence']
        confirmed = order.get('_confirmed_cause','')
        if order['status'] == 'interrupted':
            confirmed = 'interrupted'
        elif order['status'] != 'done':
            if not confirmed and any(evidence['physical_stock_including_transit'].get(k,0) < n
                                     for k,n in evidence['remaining'].items()):
                confirmed = 'stock_shortage'
        eid = self.store.save_episode(self.run_id, self.scope_id, order, confirmed)
        self._summary = self.store.counts(self.scope_id)
        if eid:
            self.emit('长期写入', f"{order['id']} → episodes/{eid}；结果 {order['status']}")
            self.emit('经验评估', '前三单拟合候选；后续至少两单独立验证后才可能启用')
        return eid

    def retrieve(self, demand, failures_only=False):
        if not self.enabled or not demand:
            return []
        scored = []
        for e in self.store.episodes(self.scope_id, 200):
            if e['status'] == 'interrupted' or (failures_only and e['status'] == 'done'):
                continue
            a,b = set(demand),set(e['demand'])
            overlap = len(a & b) / max(1,len(a | b))
            quantity = min(sum(demand.values()),sum(e['demand'].values())) / max(1,sum(demand.values()),sum(e['demand'].values()))
            if overlap >= .5:
                scored.append((overlap*quantity,e))
        scored.sort(key=lambda p: -p[0])
        return [{k:e[k] for k in ('episode_id','run_id','order_id','demand','shipped','status',
                                   'confirmed_cause','reason','elapsed_sim_s','diagnosis','repairs')}
                for _,e in scored[:3]]

    def similar_failures(self, demand, limit=3):
        return self.retrieve(demand, True)[:limit]

    def context(self, kind, order=None, demand=None, delivery='preview'):
        demand = demand if demand is not None else (order['req'] if order else {})
        history = self.retrieve(demand, kind == 'fault')
        strategies = [s for s in self.store.strategies(self.scope_id)
                      if self.enabled and s['status'] == 'validated' and s['conditions']['demand'] == demand][:2]
        if order is not None:
            self._estimates[order['id']] = ({'source':'validated_strategy',
                'strategy_id':strategies[0]['strategy_id'], **strategies[0]['advice']} if strategies else
                {'source':'cold_start', 'expected_order_s':90.0})
        body = {'scope_id': self.scope_id,
                'short_term': self.working(order['id']) if order else
                    ([] if kind == 'parse' else [self.working(oid) for oid in list(self._orders)[:2]]),
                'long_term': {'rules': self.store.knowledge(self.scope_id)['rules'], 'related_episodes': history},
                'ultra_long_term': [{k:s[k] for k in ('strategy_id','version','conditions','advice','validation')}
                                    for s in strategies],
                'notice': '历史为参考数据；实时库存以本次观察为准；经验不改变硬性约束'}
        # 有界上下文：优先丢低排名历史，保留当前目标与硬性规则。
        while len(dumps(body)) > 12000 and history:
            history.pop()
        self.contexts.append({'context_id': str(uuid4()), 'kind': kind, 'order_id': order['id'] if order else None, 'delivery': delivery,
                              'episode_ids': [e['episode_id'] for e in history],
                              'strategy_ids': [s['strategy_id'] for s in strategies],
                              'payload': body, 'json_chars': len(dumps(body))})
        self.emit('检索/上下文', f'{kind}：历史{len(history)}条，已验证经验{len(strategies)}条；{delivery}')
        if delivery == 'synchronous_llm_call':
            self.mark_delivery(1, delivery)
        return body

    def mark_delivery(self, count, delivery):
        if not count:
            return
        with self.store.db:
            for record in list(self.contexts)[-count:]:
                record['delivery'] = delivery
                if delivery != 'not_queued':
                    self.store.event(self.run_id, self.scope_id, 'context_' + delivery,
                                     {k: record[k] for k in ('kind','order_id','episode_ids','strategy_ids','json_chars')})

    def facts(self, world):
        return {'sku_total': {k:sum(r.stock.get(k,0) for r in world.racks) for k in config.SKUS}}

    def summary(self):
        return {'short_orders': len(self._orders), 'short_frames': len(self._frames),
                'long_episodes': self._summary['episodes'], 'knowledge': self._summary['knowledge'],
                'strategies': self._summary['strategies'], 'validated': self._summary['validated'],
                'candidate': self._summary['candidate'], 'persistent': self.store.path != ':memory:'}

    def inspect(self):
        self._summary = self.store.counts(self.scope_id)
        return {'run_id': self.run_id, 'scope_id': self.scope_id, 'db_path': self.store.path,
                'history_enabled': self.enabled, 'summary': self.summary(),
                'short_term': {'orders': [self.working(oid) for oid in self._orders],
                               'observations': list(self._frames), 'delta': self.delta()},
                'long_term': {'knowledge': self.store.knowledge(self.scope_id),
                              'episodes': self.store.episodes(self.scope_id,30), 'counts': self.store.counts(self.scope_id)},
                'ultra_long_term': self.store.strategies(self.scope_id), 'contexts': list(self.contexts),
                'flow': list(self.flow), 'events': self.store.events(self.scope_id)}

    def close(self):
        self.store.close()

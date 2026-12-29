"""SQLite持久层：事实、订单证据、经验版本。只在任务边界写入。"""
from __future__ import annotations
import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path
from uuid import uuid4

DEFAULT_DB = Path(__file__).resolve().parents[1] / 'data' / 'agent_memory.sqlite3'

def dumps(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(',', ':'), allow_nan=False)

def now():
    return datetime.now(timezone.utc).isoformat(timespec='seconds')

class MemoryStore:
    def __init__(self, path=None):
        self.path = str(Path(path or DEFAULT_DB).resolve()) if str(path) != ':memory:' else ':memory:'
        if self.path != ':memory:':
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self.db = sqlite3.connect(self.path, check_same_thread=False, timeout=5)
        self.db.row_factory = sqlite3.Row
        self.db.executescript('''
        CREATE TABLE IF NOT EXISTS knowledge (
          scope_id TEXT NOT NULL, fact_key TEXT NOT NULL, value_json TEXT NOT NULL,
          source TEXT NOT NULL, created_at TEXT NOT NULL, PRIMARY KEY(scope_id,fact_key));
        CREATE TABLE IF NOT EXISTS episodes (
          episode_id TEXT PRIMARY KEY, run_id TEXT NOT NULL, order_id TEXT NOT NULL,
          scope_id TEXT NOT NULL, demand_json TEXT NOT NULL, shipped_json TEXT NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('done','failed','partial','interrupted')),
          confirmed_cause TEXT NOT NULL, reason TEXT NOT NULL, diagnosis_json TEXT NOT NULL,
          repairs_json TEXT NOT NULL, trip_samples_json TEXT NOT NULL,
          elapsed_sim_s REAL NOT NULL, task_count INTEGER NOT NULL,
          delivery_trips INTEGER NOT NULL, created_at TEXT NOT NULL, UNIQUE(run_id,order_id));
        CREATE INDEX IF NOT EXISTS episode_scope ON episodes(scope_id,created_at);
        CREATE TABLE IF NOT EXISTS strategies (
          strategy_id TEXT NOT NULL, version INTEGER NOT NULL, scope_id TEXT NOT NULL,
          kind TEXT NOT NULL, conditions_json TEXT NOT NULL, advice_json TEXT NOT NULL,
          evidence_ids_json TEXT NOT NULL, validation_json TEXT NOT NULL,
          support_count INTEGER NOT NULL,
          status TEXT NOT NULL CHECK(status IN ('candidate','validated','retired')),
          created_at TEXT NOT NULL, PRIMARY KEY(strategy_id,version));
        CREATE TABLE IF NOT EXISTS memory_events (
          event_id INTEGER PRIMARY KEY AUTOINCREMENT, run_id TEXT NOT NULL,
          scope_id TEXT NOT NULL, kind TEXT NOT NULL, details_json TEXT NOT NULL, created_at TEXT NOT NULL);
        PRAGMA user_version=1;
        ''')
        # 兼容早期演示数据库，保留已有证据，不重建或清空表。
        if 'evidence_json' not in {r[1] for r in self.db.execute('PRAGMA table_info(episodes)')}:
            self.db.execute("ALTER TABLE episodes ADD COLUMN evidence_json TEXT NOT NULL DEFAULT '{}'")
        self.db.execute('PRAGMA user_version=2')
        self.db.commit()

    def event(self, run_id, scope, kind, details):
        self.db.execute('INSERT INTO memory_events(run_id,scope_id,kind,details_json,created_at) VALUES(?,?,?,?,?)',
                        (run_id, scope, kind, dumps(details), now()))

    def save_knowledge(self, run_id, scope, facts):
        with self.db:
            for key, value in facts.items():
                self.db.execute('INSERT OR IGNORE INTO knowledge VALUES(?,?,?,?,?)',
                                (scope, key, dumps(value), 'sim.world + runtime configuration', now()))
            self.event(run_id, scope, 'run_started', {'scope_id': scope})

    def knowledge(self, scope):
        return {r['fact_key']: json.loads(r['value_json']) for r in self.db.execute(
            'SELECT fact_key,value_json FROM knowledge WHERE scope_id=?', (scope,))}

    @staticmethod
    def episode(row):
        d = dict(row)
        for key in ('demand', 'shipped', 'diagnosis', 'repairs', 'trip_samples', 'evidence'):
            d[key] = json.loads(d.pop(key + '_json'))
        return d

    def episodes(self, scope, limit=50):
        return [self.episode(r) for r in self.db.execute(
            'SELECT * FROM episodes WHERE scope_id=? ORDER BY rowid DESC LIMIT ?', (scope, limit))]

    def save_episode(self, run_id, scope, order, confirmed_cause):
        eid = str(uuid4())
        with self.db:
            cur = self.db.execute('''INSERT OR IGNORE INTO episodes
                (episode_id,run_id,order_id,scope_id,demand_json,shipped_json,status,confirmed_cause,reason,
                 diagnosis_json,repairs_json,trip_samples_json,elapsed_sim_s,task_count,delivery_trips,created_at,evidence_json)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)''', (
                eid, run_id, order['id'], scope, dumps(order['req']), dumps(order.get('shipped', {})),
                order['status'], confirmed_cause, str(order.get('reason', ''))[:500],
                dumps(order.get('_diagnosis', {})), dumps(order.get('_memory_repairs', [])),
                dumps(order.get('_trip_samples', [])), round(order.get('elapsed', 0.0), 3),
                len(order['tasks']), order.get('_delivery_trips', 0), now(), dumps(order.get('_outcome_evidence', {}))))
            if not cur.rowcount:
                return None
            self.event(run_id, scope, 'episode_saved', {'episode_id': eid, 'order_id': order['id'],
                                                       'status': order['status'], 'cause': confirmed_cause})
            if order['status'] == 'done' and not order.get('reason') and not order.get('_memory_repairs'):
                self.consolidate(run_id, scope, order['req'])
        return eid

    @staticmethod
    def strategy(row):
        d = dict(row)
        for key in ('conditions', 'advice', 'evidence_ids', 'validation'):
            d[key] = json.loads(d.pop(key + '_json'))
        return d

    def strategies(self, scope):
        return [self.strategy(r) for r in self.db.execute('''
          SELECT s.* FROM strategies s WHERE s.scope_id=? AND NOT EXISTS
          (SELECT 1 FROM strategies n WHERE n.strategy_id=s.strategy_id AND n.version>s.version)
          ORDER BY s.rowid DESC LIMIT 100''', (scope,))]

    def consolidate(self, run_id, scope, demand):
        """前三单拟合耗时；后续独立订单验证，不把训练样本当验证。"""
        rows = list(self.db.execute('''SELECT episode_id,elapsed_sim_s FROM episodes
          WHERE scope_id=? AND demand_json=? AND status='done' AND reason=''
          AND repairs_json='[]' ORDER BY rowid''', (scope, dumps(demand))))
        if len(rows) < 3:
            return
        train, holdout = rows[:3], rows[3:]
        prediction = sum(r['elapsed_sim_s'] for r in train) / 3
        baseline = 90.0
        validation = {'train_count': 3, 'holdout_count': len(holdout), 'baseline_s': baseline,
                      'criterion': '至少2个后续独立订单，MAE比90秒冷启动基线降低至少10%'}
        status = 'candidate'
        if len(holdout) >= 2:
            model_mae = sum(abs(r['elapsed_sim_s'] - prediction) for r in holdout) / len(holdout)
            baseline_mae = sum(abs(r['elapsed_sim_s'] - baseline) for r in holdout) / len(holdout)
            validation.update(model_mae_s=round(model_mae, 3), baseline_mae_s=round(baseline_mae, 3))
            status = 'validated' if baseline_mae > 0 and model_mae <= baseline_mae * .9 else 'retired'
        sid = hashlib.sha256((scope + dumps(demand)).encode()).hexdigest()[:24]
        version = self.db.execute('SELECT COALESCE(MAX(version),0)+1 FROM strategies WHERE strategy_id=?', (sid,)).fetchone()[0]
        self.db.execute('INSERT INTO strategies VALUES(?,?,?,?,?,?,?,?,?,?,?)', (
            sid, version, scope, 'order_duration', dumps({'demand': demand, 'scope_id': scope}),
            dumps({'expected_order_s': round(prediction, 3), 'usage': '估时参考，不改变库存、容量和订单硬超时'}),
            dumps([r['episode_id'] for r in rows]), dumps(validation), len(rows), status, now()))
        self.event(run_id, scope, 'strategy_' + status, {'strategy_id': sid, 'version': version,
                                                       'support_count': len(rows), 'validation': validation})

    def counts(self, scope):
        def count(table, scoped=False):
            return self.db.execute('SELECT COUNT(*) FROM ' + table + (' WHERE scope_id=?' if scoped else ''),
                                   (scope,) if scoped else ()).fetchone()[0]
        strategies = self.strategies(scope)
        return {'episodes': count('episodes', True), 'all_episodes': count('episodes'),
                'knowledge': count('knowledge', True), 'strategies': len(strategies),
                'validated': sum(s['status'] == 'validated' for s in strategies),
                'candidate': sum(s['status'] == 'candidate' for s in strategies)}

    def events(self, scope, limit=40):
        result = []
        for r in self.db.execute('SELECT * FROM memory_events WHERE scope_id=? ORDER BY event_id DESC LIMIT ?', (scope, limit)):
            d = dict(r)
            d['details'] = json.loads(d.pop('details_json'))
            result.append(d)
        return result

    def close(self):
        self.db.close()

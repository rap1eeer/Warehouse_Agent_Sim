"""网页仿真的分站拣货计划和入库运输。"""
from collections import Counter, deque
from math import dist, ceil

from sim.world import TOTE_CAPACITY


def plan_picks(world, req, stations, reserved):
    """每次规划一箱。两站共享同一份可取库存，允许同一货架多趟往返。"""
    left = Counter(req)
    free = {r.id: Counter({k: max(0, r.stock.get(k, 0) - reserved.get((r.id, k), 0))
                           for k in req}) for r in world.racks}
    loads = Counter()
    tasks = []
    limit = ceil(sum(req.values()) / len(stations))
    while +left:
        best = None
        for sid in stations:
            room = min(TOTE_CAPACITY, limit - loads[sid])
            if room <= 0:
                continue
            for r in world.racks:
                stock = free[r.id]
                qty = min(room, sum(min(stock[k], left[k]) for k in left))
                if not qty:
                    continue
                distance = dist(world.station(sid).bin_pos, r.port)
                score = (loads[sid] // TOTE_CAPACITY, (distance + 5) / qty, distance)
                if best is None or score < best[0]:
                    best = (score, sid, r, qty, distance)
        if best is None:
            return []
        _, sid, rack, room, distance = best
        items = {}
        for k in sorted(left, key=left.get):
            n = min(room, left[k], free[rack.id][k])
            if n:
                items[k] = n
                room -= n
                left[k] -= n
                free[rack.id][k] -= n
                loads[sid] += n
        tasks.append(dict(id=f"T{len(tasks)+1}", rack=rack.id, items=items,
                          station=sid, shuttle=None, dist=distance))
    return tasks


def split_order(order, stations):
    """保留一个订单和回执。各站只处理自己的需求和任务。"""
    lanes = []
    for sid in stations:
        tasks = [t for t in order["tasks"] if t["station"] == sid]
        req = Counter()
        for task in tasks:
            req.update(task["items"])
        lanes.append(dict(id=order["id"], station=sid, req=dict(req), tasks=tasks,
                          shipped={}, priority=order["priority"], status="running",
                          started=order["started"]))
    return lanes


class Receiving:
    """收货口暂存，AGV 逐箱装载，完成上架才增加在架库存。"""
    def __init__(self):
        self.sequence = 0
        self.pending = deque()
        self.active = {}
        self.recent = deque(maxlen=6)
        self.received = Counter()

    def submit(self, orch, items):
        self.sequence += 1
        rid = f"IN-{self.sequence:03d}"
        record = dict(id=rid, items=dict(items), stored={}, status="running",
                      started=round(orch.w.time, 2), racks={})
        self.active[rid] = record
        for sku, count in items.items():
            while count:
                n = min(TOTE_CAPACITY, count)
                self.pending.append((rid, sku, n))
                count -= n
        orch.think(f"{rid} 收货口待上架 {sum(items.values())} 件", "plan")
        return dict(order_id=rid, status="running", items=dict(items))

    def snapshot(self):
        return list(self.active.values()) + list(self.recent)

    def dispatch(self, orch, one=False):
        w = orch.w
        if not self.pending:
            return
        idle = [s for s in w.shuttles if s.phase in ("idle", "parking")]
        dock = w.receiving_port
        for s in sorted(idle, key=lambda a: dist((a.x, a.y), dock)):
            if not self.pending:
                break
            rid, sku, n = self.pending.popleft()
            # 优先补至同类货架，同时考虑该架现存货量与在途任务。
            targets = [v.job_rack for v in w.shuttles if v.job_rack]
            rack = min(w.racks, key=lambda r: (sku not in r.stock,
                       targets.count(r.id)*6 + sum(r.stock.values()) + dist(r.port, dock)*.15))
            s.job_rack, s.job_order, s.job_qty = rack.id, rid, {sku: n}
            s.phase = "to_receive"
            w._go(s, dock)
            orch.think(f"{rid} 派 {s.id} 到收货口取 {sku}×{n} → {rack.id}", "dispatch")
            if one:
                break

    def arrive(self, orch, event):
        rec = self.active[event["order"]]
        rack = event["rack"]
        for sku, n in event["items"].items():
            self.received[sku] += n
            rec["stored"][sku] = rec["stored"].get(sku, 0) + n
            rec["racks"][rack] = rec["racks"].get(rack, 0) + n
            orch.think(f"{rec['id']} {event['by']} 将 {sku}×{n} 上架至 {rack}", "event")
        if rec["stored"] == rec["items"]:
            rec["status"] = "done"
            rec["elapsed"] = round(orch.w.time - rec["started"], 2)
            self.recent.appendleft(self.active.pop(rec["id"]))
            orch.think(f"{rec['id']} 全部上架完成", "done")

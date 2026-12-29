"""同一仿真时刻的库存对账。调用者负责持有 Engine.lock。"""
from collections import Counter

from sim.world import SKUS
from .orchestrator import parse_requirements


def stock_report(orch):
    world = orch.w
    waiting = Counter()
    outstanding = Counter()
    moving = Counter()
    inbound = Counter()
    for rec in orch.receiving.active.values():
        inbound.update(rec["items"])
        inbound.subtract(rec["stored"])
    for text in orch.queue:
        waiting.update(parse_requirements(text))
    for order in orch.orders:
        for sku, qty in order["req"].items():
            outstanding[sku] += max(0, qty - order["shipped"].get(sku, 0))

    # 装车时已扣货架，送到出库口才算交付。中间各位置互不重叠。
    for shuttle in world.shuttles:
        if shuttle.job_station:
            moving.update(shuttle.load or {})
    for station in world.stations:
        moving.update(station.totes)
        moving.update(station.bin_items)
    for robot in world.humanoids:
        moving.update(robot.carrying or {})

    rows = []
    totals = Counter()
    for sku in SKUS:
        racks = [{"id": rack.id, "qty": rack.stock[sku]}
                 for rack in world.racks if rack.stock.get(sku, 0) > 0]
        on_hand = sum(r["qty"] for r in racks)
        # 单件只占用一次。拣货后从在架预留转入流转中，排队订单单列。
        reserved = max(0, outstanding[sku] - moving[sku])
        values = dict(on_hand=on_hand, reserved=reserved, queued=waiting[sku],
                      inbound=inbound[sku], received=orch.receiving.received[sku],
                      available=max(0, on_hand - reserved - waiting[sku]),
                      moving=moving[sku], delivered=orch.delivered_by_sku.get(sku, 0))
        totals.update(values)
        rows.append(dict(sku=sku, racks=racks, **values))
    return dict(ok=True, rows=rows, totals=dict(totals), time=round(world.time, 1),
                paused=False, orders=len(orch.orders), queue=len(orch.queue))


def require_stock(orch, items):
    from .tools import ToolError
    for row in stock_report(orch)["rows"]:
        sku, available = row["sku"], row["available"]
        if items.get(sku, 0) > available:
            raise ToolError("INSUFFICIENT_STOCK",
                            f"SKU-{sku} 仅剩 {available} 件可下单，请调整数量。", 409)

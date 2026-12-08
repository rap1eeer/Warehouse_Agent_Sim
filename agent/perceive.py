"""感知层：把仿真世界压成「给模型看的那一小段文本」。

为什么需要这一层：世界快照有几十个字段、几百个数字，全塞进 prompt 既贵又干扰。
agent 只需要知道「哪些货架有货、工位缺什么、哪些车闲着」——这才是决策相关的量。

所以这里做的不是「转发状态」，而是**按决策点裁剪**：
  · command_view  给语义解析用：有哪些 SKU、库存够不够
  · dispatch_view 给派工用：候选任务、空闲车、各工位缺口
  · fault_view    给归因用：订单进度、设备在干什么、最近发生了什么
"""

from __future__ import annotations

from typing import Dict, List

from sim.world import BIN_CAPACITY, SKUS, TOTE_CAPACITY, World


def _sku_items(d: Dict[str, int]) -> str:
    if not d:
        return "无"
    return "、".join(f"{k}×{v}" for k, v in sorted(d.items()))


def stock_summary(w: World) -> Dict[str, int]:
    total: Dict[str, int] = {}
    for r in w.racks:
        for k, v in r.stock.items():
            total[k] = total.get(k, 0) + v
    return total


def command_view(w: World, text: str) -> dict:
    """命令解析视图：可用 SKU 清单 + 各自总库存。数量级很小，全文给模型。"""
    stock = stock_summary(w)
    return {
        "command": text,
        "sku_inventory": {k: stock.get(k, 0) for k in SKUS},
        "sku_colors": {k: k for k in SKUS},
        "rules": {
            "single_order_max_items": 30,
            "bin_capacity": BIN_CAPACITY,
            "tote_capacity": TOTE_CAPACITY,
        },
    }


def dispatch_view(w: World, orch, candidates: List[dict]) -> dict:
    """派工视图：候选任务 + 空闲车 + 各订单的缺口。

    candidates 由 orchestrator 构造，已经过滤掉无货、无停靠位的任务，
    所以模型看到的一定都是可执行项 —— 它只负责排序，不负责可行性。
    """
    idle = [s for s in w.shuttles if s.phase in ("idle", "parking")]
    orders = []
    for o in orch.orders:
        if o["status"] != "running":
            continue
        st = w.station(o["station"])
        if st is None:
            continue
        incoming: Dict[str, int] = dict(st.totes)
        for sh in w.shuttles:
            if sh.job_station == st.id and sh.job_order == o["id"]:
                src = sh.load if sh.load else (sh.job_qty if sh.phase in ("to_rack", "loading") else {})
                for k, v in src.items():
                    incoming[k] = incoming.get(k, 0) + v
        need = {}
        for k, v in o["req"].items():
            left = v - o.get("shipped", {}).get(k, 0) - st.bin_items.get(k, 0)
            if left > 0:
                need[k] = left
        orders.append(
            {
                "id": o["id"],
                "station": o["station"],
                "elapsed_s": round(o.get("elapsed", 0.0), 1),
                "demand": o["req"],
                "shipped": o.get("shipped", {}),
                "shortage": need,
                "at_station": dict(st.bin_items),
                "inbound": incoming,
                "pending_trips": sum(1 for t in o["tasks"] if t["shuttle"] is None),
            }
        )

    return {
        "idle_shuttles": [{"id": s.id, "pos": [round(s.x, 1), round(s.y, 1)]} for s in idle],
        "candidates": [
            {
                "task": c["task_id"],
                "order": c["order"],
                "rack": c["rack"],
                "items": c["items"],
                "distance_m": round(c["dist"], 1),
                "fills_shortage": c["fills_gap"],
            }
            for c in candidates
        ],
        "orders": orders,
        "shuttle_count": len(w.shuttles),
    }


def fault_view(w: World, orch, order: dict) -> dict:
    """归因视图：这单卡在哪、设备在做什么、最近发生了什么。"""
    st = w.station(order["station"])
    arm = w.arm_of(order["station"]) if st else None
    demand = sum(order["req"].values()) or 1
    shipped_n = sum(order.get("shipped", {}).values())
    station_n = sum(st.bin_items.values()) + sum(st.totes.values()) if st else 0
    shuttles = [
        {
            "id": s.id,
            "phase": s.phase,
            "order": s.job_order,
            "rack": s.job_rack,
            "load": s.load or s.job_qty or None,
        }
        for s in w.shuttles
        if s.job_order == order["id"] or s.phase in ("idle", "parking")
    ]
    return {
        "order": {
            "id": order["id"],
            "station": order["station"],
            "demand": order["req"],
            "shipped": order.get("shipped", {}),
            "elapsed_s": round(order.get("elapsed", 0.0), 1),
            "idle_since_s": round(order.get("idle_s", 0.0), 1),
            "pending_trips": sum(1 for t in order["tasks"] if t["shuttle"] is None),
            "failed_trips": [t for t in order["tasks"] if t["shuttle"] in ("skip", "drop")],
        },
        "station": {
            "buffer": dict(st.totes) if st else {},
            "bin": dict(st.bin_items) if st else {},
            "bin_capacity": BIN_CAPACITY,
            "arm_phase": arm.phase if arm else "none",
            "free_bays": len([b for b, own in (st.bay_owner.items() if st else []) if own is None]),
        },
        "progress": {
            "demanded": demand,
            "shipped": shipped_n,
            "held_at_station": station_n,
            "fill_ratio": round((shipped_n + station_n) / demand, 2),
            "shortfall": max(0, demand - shipped_n - station_n),
        },
        "inventory_total": {
            k: sum(r.stock.get(k, 0) for r in w.racks)
            for k in {k for r in w.racks for k in r.stock}
        },
        "shuttles": shuttles,
        "recent_log": [f"{l['text']}" for l in orch.log[-8:]],
    }

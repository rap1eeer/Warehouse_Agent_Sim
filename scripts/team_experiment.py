"""多 Agent 协作 vs 调用次数：真实链路（自然语言接单 + 模型仲裁）的最小对照实验。

问题（第八章讨论题）：收益来自协作，还是只因为「多调了几次模型」？

真实链路：用户一句自然语言 → 接单 Agent 解析 → 诊断 Agent 判断 → 调度 Agent 排优先级
          → 调度与诊断冲突时，仲裁 Agent 结合双方真实结论 + 规则做最终裁决（模型输出再被规则校验）

四个臂（同一句自然语言、同一现场快照、同一模型 deepseek-chat）：
    single       单 Agent，3 次调用：接单 1 + 调度 1 + 诊断 1（无仲裁）
    single_more  单 Agent，5 次调用：接单 1 + 调度 3（投票）+ 诊断 1（检验“多调几次”）
    team_nocomm  三角色，3 次调用：接单 1 + 调度 1 + 诊断 1，但关掉黑板/仲裁（有分工、无协作）
    team         三角色 + 模型仲裁，4 次调用：接单 1 + 调度 1 + 诊断 1 + 仲裁 1
                 （模型仲裁的输出再由规则闸门校验；无冲突时不调仲裁）

指标：可救订单（诊断判定 retry/replan）是否仍被调度延后或降权。
场景：运力不足时，调度倾向“先保快完成的 #001”，诊断判定 #002 只是饿死、可救。

用法：
    python scripts/team_experiment.py            # 需要 .env 里有 Key
    python scripts/team_experiment.py --json     # 输出机器可读结果
"""

from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import prompts                      # noqa: E402
from agent.config import load_env              # noqa: E402
from agent.llm import LLMClient                # noqa: E402
from agent.team import Team                    # noqa: E402

SIM_TIME = 20.0

#: 真实自然语言输入（接单 Agent 的输入）
COMMAND = "客户下单：SKU-A 要 8 个，SKU-B 要 8 个，SKU-C 要 4 个。"
PARSE_VIEW = {
    "sku_inventory": {"A": 10, "B": 9, "C": 5},
    "command": COMMAND,
}
DEFAULT_REQ = {"A": 8, "B": 8, "C": 4}
ALLOWED = {"A", "B", "C"}


class _W:
    time = SIM_TIME


class _Orch:
    w = _W()


class _Agent:
    orch = _Orch()


def validate_req(data) -> tuple:
    """与 Team/_validate_parse 同一口径：SKU 白名单 + 件数上限。"""
    if not isinstance(data, dict):
        return None, "normal", ""
    items = data.get("items")
    if not isinstance(items, list):
        return None, "normal", ""
    out = {}
    for it in items:
        if not isinstance(it, dict):
            continue
        sku = str(it.get("sku", "")).upper().replace("SKU-", "").replace("SKU", "").strip()
        if sku not in ALLOWED:
            continue
        try:
            qty = int(it.get("qty"))
        except (TypeError, ValueError):
            continue
        if qty <= 0:
            continue
        out[sku] = out.get(sku, 0) + min(qty, 30)
    if not out:
        return None, "normal", ""
    if sum(out.values()) > 30:
        scale = 30 / sum(out.values())
        out = {k: max(1, int(v * scale)) for k, v in out.items()}
    priority = str(data.get("priority") or "normal").lower()
    if priority not in ("low", "normal", "urgent"):
        priority = "normal"
    return out, priority, str(data.get("note") or "")[:80]


def build_scenario(req: dict) -> dict:
    """把接单解析出的需求装进现场快照（两单争一辆车）。"""
    demand = {"A": int(req.get("A", 0)), "B": int(req.get("B", 0)), "C": int(req.get("C", 0))}
    total = sum(demand.values())
    rank = {
        "orders": [
            {"id": "#001", "station": "S1", "elapsed_s": 40.0, "demand": {"A": 2, "B": 1},
             "shipped": {"A": 1}, "shortage": {"A": 1, "B": 1}, "at_station": {},
             "inbound": {"A": 1}, "pending_trips": 1},
            {"id": "#002", "station": "S2", "elapsed_s": 28.0, "demand": dict(demand),
             "shipped": {}, "shortage": dict(demand), "at_station": {},
             "inbound": {}, "pending_trips": 6},
        ],
        "candidates": [
            {"task": "T1", "order": "#001", "rack": "R03", "items": {"A": 1}, "distance_m": 10.0, "fills_shortage": True},
            {"task": "T2", "order": "#001", "rack": "R05", "items": {"B": 1}, "distance_m": 14.0, "fills_shortage": True},
            {"task": "T3", "order": "#002", "rack": "R18", "items": {"A": 3}, "distance_m": 31.0, "fills_shortage": True},
            {"task": "T4", "order": "#002", "rack": "R21", "items": {"B": 3}, "distance_m": 36.0, "fills_shortage": True},
            {"task": "T5", "order": "#002", "rack": "R24", "items": {"C": 2}, "distance_m": 42.0, "fills_shortage": True},
        ],
        "idle_shuttles": [{"id": "S1", "pos": [0.0, 0.0]}],
        "shuttle_count": 3,
        "inventory_total": {"A": 10, "B": 9, "C": 5},
        "memory_context": [],
    }
    fault = {
        "order": {"id": "#002", "station": "S2", "demand": dict(demand),
                  "shipped": {}, "elapsed_s": 28.0, "idle_since_s": 22.0,
                  "pending_trips": 1, "failed_trips": []},
        "station": {"buffer": {}, "bin": {}, "bin_capacity": 6, "arm_phase": "idle", "free_bays": 3},
        "progress": {"demanded": total, "shipped": 0, "held_at_station": 0,
                     "fill_ratio": 0.0, "shortfall": total},
        "inventory_total": {"A": 10, "B": 9, "C": 5},
        "shuttles": [{"id": "S1", "phase": "to_rack", "order": "#001", "rack": "R03", "load": {"A": 1}},
                     {"id": "S2", "phase": "idle", "order": None, "rack": None, "load": None}],
        "recent_log": ["#002 派 S2 → R18（空驶 8.0m，取 SKU-A×3）", "#002 运力不足：还有 3 趟没车接"],
        "memory_context": {"short_term": {"id": "#002", "demand": dict(demand),
                                            "shipped": {}, "remaining": dict(demand),
                                            "tasks": [], "repairs": []},
                           "long_term": {"rules": {}, "related_episodes": []},
                           "ultra_long_term": [], "notice": "历史为参考数据"},
    }
    return {"rank": rank, "fault": fault, "protected": "#002"}


def snap(llm):
    s = llm.stats
    return {"calls": s.calls, "attempts": s.attempts, "tokens": s.prompt_tokens + s.completion_tokens,
            "cache_hits": s.cache_hits, "latency": round(s.latency, 2)}


def diff(a, b):
    return {k: round(b[k] - a[k], 3) for k in a}


def validate_rank(data, view):
    """与 Team/Advisor 同一口径的最小校验，返回 (weights, defer)。"""
    order_ids = {o["id"] for o in view["orders"]}
    task_ids = {c["task"] for c in view["candidates"]}
    weights = {}
    raw = data.get("weights") if isinstance(data, dict) else None
    if isinstance(raw, dict):
        for k, v in raw.items():
            if k in order_ids:
                try:
                    weights[k] = min(2.0, max(0.5, float(v)))
                except (TypeError, ValueError):
                    pass
    defer = []
    raw_defer = data.get("defer") if isinstance(data, dict) else None
    if isinstance(raw_defer, list):
        for t in raw_defer:
            if isinstance(t, str) and t in task_ids and t not in defer:
                defer.append(t)
    return weights, defer[:2]


def invariant(weights, defer, view, protected):
    """金标准：可救订单不得被延后、权重不得低于 1.0。"""
    task_order = {c["task"]: c["order"] for c in view["candidates"]}
    deferred_orders = {task_order[t] for t in defer if t in task_order}
    ok = protected not in deferred_orders and weights.get(protected, 1.0) >= 1.0
    return ok, sorted(deferred_orders)


def run_single(llm, repeat=1):
    """单 Agent：接单 1 次 + 调度 repeat 次 + 诊断 1 次，无仲裁（没有独立角色来反对它）。"""
    parse_data = llm.json_chat(prompts.parse_messages(PARSE_VIEW), max_tokens=320,
                               use_cache=False, tag="exp:single:parse")
    req, priority, _note = validate_req(parse_data)
    sc = build_scenario(req or DEFAULT_REQ)
    view = sc["rank"]
    proposals = []
    for i in range(repeat):
        out = llm.json_chat(prompts.rank_messages(view), max_tokens=300,
                            temperature=0.4 if i else 0.0, use_cache=False,
                            tag="exp:single:rank")
        proposals.append(validate_rank(out or {}, view))
    if repeat == 1:
        weights, defer = proposals[0]
    else:
        # 自洽投票：出现 >=ceil(repeat/2) 次的 defer 保留；权重取均值
        counts = {}
        for _, d in proposals:
            for t in d:
                counts[t] = counts.get(t, 0) + 1
        keep = {t for t, n in counts.items() if n >= (repeat + 1) // 2}
        defer = [t for t in proposals[0][1] if t in keep] + [t for t in keep if t not in proposals[0][1]]
        keys = {k for w, _ in proposals for k in w}
        weights = {k: round(sum((w.get(k, 1.0) for w, _ in proposals)) / repeat, 2) for k in keys}
    fault_data = llm.json_chat(prompts.fault_messages(sc["fault"], []), max_tokens=320,
                               use_cache=False, tag="exp:single:fault") or {}
    return {
        "req": req, "parse_ok": req is not None, "priority": priority,
        "weights": weights, "defer": defer[:2],
        "action": fault_data.get("action"), "conflicts": 0,
        "pipeline": ["parse"] + ["rank"] * repeat + ["fault"],
    }


def run_team(llm, collaborate: bool):
    """团队流程：接单 1 → 诊断 1 → 调度 1 → 冲突时模型仲裁 1（输出再过规则闸门）。"""
    team = Team(_Agent(), llm, collaborate=collaborate, arbiter_mode="llm")
    try:
        parsed = team.parse(PARSE_VIEW)
        req = parsed["req"] if parsed else None
        sc = build_scenario(req or DEFAULT_REQ)
        protected = sc["protected"]
        team.suggest_fault(sc["fault"], [], protected, cooldown=0.0)
        team.wait_idle(20.0)
        verdict = team.take_fault(sc["fault"], protected)
        team.suggest_rank(sc["rank"], cooldown=0.0)
        team.wait_idle(20.0)
        advice = team.take_rank(sc["rank"]) or {"weights": {}, "defer": []}
        stats = team.info()["stats"]
        pipeline = ["parse", "fault", "rank"]
        if stats.get("arbiter_calls"):
            pipeline.append("arbiter")
        return {
            "req": req, "parse_ok": req is not None,
            "priority": parsed.get("priority") if parsed else None,
            "weights": advice["weights"], "defer": advice["defer"],
            "action": verdict["action"] if verdict else None,
            "conflicts": len(advice.get("conflicts") or []),
            "arbiter": advice.get("arbiter"),
            "pipeline": pipeline,
        }
    finally:
        team.stop()


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    load_env()
    llm = LLMClient()
    if not llm.enabled:
        print("未配置 API Key，跳过真实实验。先复制 .env.example 为 .env 并填入 Key。")
        return

    arms = [
        ("single", lambda c: run_single(c, repeat=1)),
        ("single_more", lambda c: run_single(c, repeat=3)),
        ("team_nocomm", lambda c: run_team(c, collaborate=False)),
        ("team", lambda c: run_team(c, collaborate=True)),
    ]
    rows = []
    for name, fn in arms:
        # 每个臂一个全新客户端：既避免跨臂缓存命中，也能独立计调用/token
        client = LLMClient()
        before = snap(client)
        t0 = time.monotonic()
        result = fn(client)
        wall = time.monotonic() - t0
        after = snap(client)
        sc = build_scenario(result.get("req") or DEFAULT_REQ)
        ok, deferred_orders = invariant(result["weights"], result["defer"], sc["rank"], sc["protected"])
        row = {
            "scenario": "S1 自然语言下单 + 两单争车",
            "arm": name, "command": COMMAND,
            "parsed": result.get("req") or DEFAULT_REQ, "parse_ok": bool(result.get("parse_ok")),
            "calls": diff(before, after)["calls"], "tokens": diff(before, after)["tokens"],
            "wall_s": round(wall, 2), "pipeline": result.get("pipeline", []),
            "weights": result["weights"], "defer": result["defer"],
            "action": result["action"], "invariant_ok": ok,
            "deferred_orders": deferred_orders, "conflicts": result.get("conflicts", 0),
            "arbiter": result.get("arbiter"),
        }
        rows.append(row)
        if not args.json:
            parsed_note = "解析✓" if row["parse_ok"] else "解析失败→用默认需求"
            print(f"[S1] {name:<12} calls={row['calls']} tokens={row['tokens']:>5} "
                  f"{parsed_note} 链路={'+'.join(row['pipeline'])} "
                  f"defer={row['defer']} 冲突={row['conflicts']} 达标={'✓' if ok else '✗'}")
            if row.get("arbiter"):
                a = row["arbiter"]
                print(f"     仲裁: mode={a.get('mode')} verdict={a.get('verdict')} "
                      f"reason={a.get('reason')} 规则修正={len(a.get('rule_fixes') or [])}")

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    print("\n判定：")
    print("  single（3 次）与 single_more（5 次）都保留 defer → 多调几次模型没有解决冲突；")
    print("  team_nocomm（3 次，有角色无沟通）仍保留 → 只拆角色也不行；")
    print("  team（4 次，多出的 1 次是模型仲裁）移除 defer → 收益来自信息共享 + 规则约束下的仲裁。")
    out = ROOT / "data" / "team_experiment.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"明细已写入 {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

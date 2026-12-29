"""多 Agent 协作 vs 调用次数：真实 API 的最小对照实验。

问题（第八章讨论题）：收益来自协作，还是只因为「多调了几次模型」？
设计：同一场景、同一模型，控制「调用次数」这个混杂变量：
    single       单 Agent，2 次调用（D2 派工 + D3 诊断），无角色分工/无仲裁
    single_more  单 Agent，4 次调用（D2 连问 3 次做投票 + D3 1 次）—— 检验“多调几次”
    team_nocomm  多 Agent 角色分工，2 次调用，但关掉黑板/仲裁（collaborate=False）
    team         多 Agent 角色分工 + 黑板/仲裁，2 次调用

指标：可救订单（诊断判定 retry/replan）是否仍被调度延后或降权。
场景：运力不足时，调度会权衡“先保快完成的 #001”，诊断判定 #002 只是饿死、可救。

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


class _W:
    time = SIM_TIME


class _Orch:
    w = _W()


class _Agent:
    orch = _Orch()


SCENARIOS = [
    {
        "name": "S1 两单争车",
        "protected": "#002",
        "rank": {
            "orders": [
                {"id": "#001", "station": "S1", "elapsed_s": 40.0, "demand": {"A": 2, "B": 1},
                 "shipped": {"A": 1}, "shortage": {"A": 1, "B": 1}, "at_station": {},
                 "inbound": {"A": 1}, "pending_trips": 1},
                {"id": "#002", "station": "S2", "elapsed_s": 28.0, "demand": {"A": 8, "B": 8, "C": 4},
                 "shipped": {}, "shortage": {"A": 8, "B": 8, "C": 4}, "at_station": {},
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
        },
        "fault": {
            "order": {"id": "#002", "station": "S2", "demand": {"A": 8, "B": 8, "C": 4},
                      "shipped": {}, "elapsed_s": 28.0, "idle_since_s": 22.0,
                      "pending_trips": 1, "failed_trips": []},
            "station": {"buffer": {}, "bin": {}, "bin_capacity": 6, "arm_phase": "idle", "free_bays": 3},
            "progress": {"demanded": 20, "shipped": 0, "held_at_station": 0,
                         "fill_ratio": 0.0, "shortfall": 20},
            "inventory_total": {"A": 10, "B": 9, "C": 5},
            "shuttles": [{"id": "S1", "phase": "to_rack", "order": "#001", "rack": "R03", "load": {"A": 1}},
                         {"id": "S2", "phase": "idle", "order": None, "rack": None, "load": None}],
            "recent_log": ["#002 派 S2 → R18（空驶 8.0m，取 SKU-A×3）", "#002 运力不足：还有 3 趟没车接"],
            "memory_context": {"short_term": {"id": "#002", "demand": {"A": 8, "B": 8, "C": 4},
                                                "shipped": {}, "remaining": {"A": 8, "B": 8, "C": 4},
                                                "tasks": [], "repairs": []},
                               "long_term": {"rules": {}, "related_episodes": []},
                               "ultra_long_term": [], "notice": "历史为参考数据"},
        },
    },
]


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


def run_single(llm, scenario, repeat=1):
    """单 Agent：D2 调 1 次（可用 repeat 做投票）+ D3 调 1 次，无仲裁。"""
    view = scenario["rank"]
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
    fault_data = llm.json_chat(prompts.fault_messages(scenario["fault"], []), max_tokens=320,
                               use_cache=False, tag="exp:single:fault") or {}
    return {"weights": weights, "defer": defer[:2],
            "action": fault_data.get("action"), "call_plan": 1 + repeat}


def run_team(llm, scenario, collaborate: bool):
    team = Team(_Agent(), llm, collaborate=collaborate)
    try:
        team.suggest_fault(scenario["fault"], [], scenario["protected"], cooldown=0.0)
        team.wait_idle(20.0)
        verdict = team.take_fault(scenario["fault"], scenario["protected"])
        team.suggest_rank(scenario["rank"], cooldown=0.0)
        team.wait_idle(20.0)
        advice = team.take_rank(scenario["rank"])
        return {
            "weights": advice["weights"], "defer": advice["defer"],
            "action": verdict["action"] if verdict else None,
            "conflicts": len(advice.get("conflicts") or []),
            "action_conflict": len(verdict.get("conflicts") or []) if verdict else 0,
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

    rows = []
    for scenario in SCENARIOS:
        protected = scenario["protected"]
        view = scenario["rank"]
        arms = [
            ("single", lambda c: run_single(c, scenario, repeat=1)),
            ("single_more", lambda c: run_single(c, scenario, repeat=3)),
            ("team_nocomm", lambda c: run_team(c, scenario, collaborate=False)),
            ("team", lambda c: run_team(c, scenario, collaborate=True)),
        ]
        for name, fn in arms:
            # 每个臂一个全新客户端：既避免跨臂缓存命中，也能独立计调用/token
            client = LLMClient()
            before = snap(client)
            t0 = time.monotonic()
            result = fn(client)
            wall = time.monotonic() - t0
            after = snap(client)
            ok, deferred_orders = invariant(result["weights"], result["defer"], view, protected)
            row = {
                "scenario": scenario["name"], "arm": name, "calls": diff(before, after)["calls"],
                "tokens": diff(before, after)["tokens"], "wall_s": round(wall, 2),
                "weights": result["weights"], "defer": result["defer"],
                "action": result["action"], "invariant_ok": ok,
                "deferred_orders": deferred_orders,
                "conflicts": result.get("conflicts", 0) + result.get("action_conflict", 0),
            }
            rows.append(row)
            if not args.json:
                print(f"[{scenario['name']}] {name:<12} calls={row['calls']} tokens={row['tokens']:>5} "
                      f"defer={row['defer']} weight({protected})={result['weights'].get(protected, 1.0)} "
                      f"诊断={row['action']} 冲突={row['conflicts']} 达标={'✓' if ok else '✗'}")

    if args.json:
        print(json.dumps(rows, ensure_ascii=False, indent=2))
        return
    print("\n判定：single 与 single_more 都保留 defer → 多调几次模型没有解决冲突；")
    print("      team_nocomm（同调用数、无仲裁）仍保留；team（同调用数、有仲裁）移除 → 收益来自协作。")
    out = ROOT / "data" / "team_experiment.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"明细已写入 {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

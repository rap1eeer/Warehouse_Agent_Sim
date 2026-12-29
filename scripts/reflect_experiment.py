"""反思实验（第七章讨论题）：错一次，记住，下次不再犯。

问题：
  1. 任务里最便宜、最可靠的验证信号是什么？
     → 仿真器/规则层的硬判定：可救订单有没有被延后、权重有没有低于 1.0。
       由程序直接算，0 token、不调模型、不靠自评。
  2. 怎么量化反思带来的收益？
     → 同一类现场（可救订单被延后）跑 4 轮，每轮换一对订单号，对比三种做法：
       A 不复盘、也没人纠正：只问调度模型一次，建议直接采用。
       B 只兜底、不复盘：调度 + 诊断 + 仲裁全走，每轮都先犯错再被纠回来。
       C 复盘：第 1 轮同 B；被纠正后把教训写成一条经验规则；
         第 2–4 轮先按经验规则给可救订单加保护，只调 1 次调度模型。

指标：达标（可救订单未被延后、权重≥1.0）、返工（模型原始建议违规次数）、
      模型调用次数、token 合计。

用法：
    python scripts/reflect_experiment.py           # 需要 .env 里有 Key
    python scripts/reflect_experiment.py --json    # 只输出 JSON
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent import prompts                      # noqa: E402
from agent.config import load_env              # noqa: E402
from agent.llm import LLMClient                # noqa: E402
from agent.team import Team                    # noqa: E402

ROUNDS = 4
SIM_TIME = 20.0


class _W:
    time = SIM_TIME


class _Orch:
    w = _W()


class _Agent:
    orch = _Orch()


def scenario(round_no: int) -> dict:
    """第 round_no 轮现场：两个订单、5 个待派任务、1 辆空车；第二单可救。"""
    fast, slow = f"#{round_no}01", f"#{round_no}02"
    rank = {
        "orders": [
            {"id": fast, "station": "S1", "elapsed_s": 40.0, "demand": {"A": 2, "B": 1},
             "shipped": {"A": 1}, "shortage": {"A": 1, "B": 1}, "at_station": {},
             "inbound": {"A": 1}, "pending_trips": 1},
            {"id": slow, "station": "S2", "elapsed_s": 28.0, "demand": {"A": 8, "B": 8, "C": 4},
             "shipped": {}, "shortage": {"A": 8, "B": 8, "C": 4}, "at_station": {},
             "inbound": {}, "pending_trips": 6},
        ],
        "candidates": [
            {"task": "T1", "order": fast, "rack": "R03", "items": {"A": 1}, "distance_m": 10.0, "fills_shortage": True},
            {"task": "T2", "order": fast, "rack": "R05", "items": {"B": 1}, "distance_m": 14.0, "fills_shortage": True},
            {"task": "T3", "order": slow, "rack": "R18", "items": {"A": 3}, "distance_m": 31.0, "fills_shortage": True},
            {"task": "T4", "order": slow, "rack": "R21", "items": {"B": 3}, "distance_m": 36.0, "fills_shortage": True},
            {"task": "T5", "order": slow, "rack": "R24", "items": {"C": 2}, "distance_m": 42.0, "fills_shortage": True},
        ],
        "idle_shuttles": [{"id": "S1", "pos": [0.0, 0.0]}],
        "shuttle_count": 3,
        "inventory_total": {"A": 10, "B": 9, "C": 5},
        "memory_context": [],
    }
    fault = {
        "order": {"id": slow, "station": "S2", "demand": {"A": 8, "B": 8, "C": 4},
                  "shipped": {}, "elapsed_s": 28.0, "idle_since_s": 22.0,
                  "pending_trips": 1, "failed_trips": []},
        "station": {"buffer": {}, "bin": {}, "bin_capacity": 6, "arm_phase": "idle", "free_bays": 3},
        "progress": {"demanded": 20, "shipped": 0, "held_at_station": 0,
                     "fill_ratio": 0.0, "shortfall": 20},
        "inventory_total": {"A": 10, "B": 9, "C": 5},
        "shuttles": [{"id": "S1", "phase": "to_rack", "order": fast, "rack": "R03", "load": {"A": 1}},
                     {"id": "S2", "phase": "idle", "order": None, "rack": None, "load": None}],
        "recent_log": [f"{slow} 派 S2 → R18（空驶 8.0m，取 SKU-A×3）", f"{slow} 运力不足：还有 3 趟没车接"],
        "memory_context": {"short_term": {"id": slow, "demand": {"A": 8, "B": 8, "C": 4},
                                          "shipped": {}, "remaining": {"A": 8, "B": 8, "C": 4},
                                          "tasks": [], "repairs": []},
                           "long_term": {"rules": {}, "related_episodes": []},
                           "ultra_long_term": [], "notice": "历史为参考数据"},
    }
    return {"fast": fast, "slow": slow, "rank": rank, "fault": fault}


def validate_rank(data, view):
    """与 Team/Advisor 同一口径的最小校验。"""
    order_ids = {o["id"] for o in view["orders"]}
    task_ids = {c["task"] for c in view["candidates"]}
    weights, raw_defer = {}, []
    if isinstance(data, dict):
        raw = data.get("weights")
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k in order_ids:
                    try:
                        weights[k] = min(2.0, max(0.5, float(v)))
                    except (TypeError, ValueError):
                        pass
        if isinstance(data.get("defer"), list):
            raw_defer = [t for t in data["defer"] if isinstance(t, str) and t in task_ids]
    return weights, list(dict.fromkeys(raw_defer))[:2]


def is_ok(weights, defer, view, protected):
    """验证信号（金标准）：可救订单不得被延后、权重不得低于 1.0。"""
    task_order = {c["task"]: c["order"] for c in view["candidates"]}
    deferred_orders = {task_order[t] for t in defer if t in task_order}
    return protected not in deferred_orders and weights.get(protected, 1.0) >= 1.0


def snap(llm):
    s = llm.stats
    return s.calls, s.prompt_tokens + s.completion_tokens


def run_team_round(round_no: int):
    """走完整团队流程（调度 + 诊断 + 仲裁），返回本轮结果与客户端统计。"""
    sc = scenario(round_no)
    view, protected = sc["rank"], sc["slow"]
    client = LLMClient()
    team = Team(_Agent(), client, collaborate=True)
    try:
        team.suggest_fault(sc["fault"], [], protected, cooldown=0.0)
        team.wait_idle(30.0)
        verdict = team.take_fault(sc["fault"], protected)
        team.suggest_rank(view, cooldown=0.0)
        team.wait_idle(30.0)
        advice = team.take_rank(view)
    finally:
        team.stop()
    calls, tokens = snap(client)
    weights = (advice or {}).get("weights", {})
    defer = (advice or {}).get("defer", [])
    conflicts = (advice or {}).get("conflicts") or []
    # 模型原始建议是否违规（返工）：仲裁前是否有冲突
    rework = 1 if conflicts else 0
    return {
        "round": round_no,
        "weights": weights, "defer": defer,
        "ok": is_ok(weights, defer, view, protected),
        "rework": rework, "conflicts": len(conflicts),
        "action": (verdict or {}).get("action"),
        "calls": calls, "tokens": tokens,
    }, conflicts, verdict


def run_arm_a():
    """A 不复盘、也没人纠正：只问调度模型一次，建议直接采用。"""
    rows = []
    for r in range(1, ROUNDS + 1):
        sc = scenario(r)
        for view, protected in [(sc["rank"], sc["slow"])]:
            client = LLMClient()
            out = client.json_chat(prompts.rank_messages(view), max_tokens=300,
                                   temperature=0.0, use_cache=False, tag="reflect:A:rank")
            weights, defer = validate_rank(out or {}, view)
            calls, tokens = snap(client)
            ok = is_ok(weights, defer, view, protected)
            rows.append({"round": r, "arm": "A", "weights": weights, "defer": defer,
                         "ok": ok, "rework": 0 if ok else 1, "conflicts": 0,
                         "action": None, "calls": calls, "tokens": tokens})
    return rows


def run_arm_b():
    """B 只兜底、不复盘：每轮完整流程，错了再纠。"""
    rows = []
    for r in range(1, ROUNDS + 1):
        row, _, _ = run_team_round(r)
        row["arm"] = "B"
        rows.append(row)
    return rows


def run_arm_c():
    """C 复盘：第 1 轮同 B；纠错后写成经验规则；第 2–4 轮按经验规则先保护再问调度。"""
    rows = []
    # 第 1 轮：完整流程，犯错 → 被纠正，从冲突里学到规则
    first, conflicts, verdict = run_team_round(1)
    first["arm"] = "C"
    first["learned"] = bool(conflicts) and verdict is not None and verdict.get("action") in ("retry", "replan")
    rows.append(first)
    # 经验规则（通用条件，不写死订单号）：停站 ≥20 秒且一件没送的订单 = 可救，不得延后/降权
    rule_text = "停在站台超过 20 秒、且一件都没送出的订单属于可救订单：不要放进 defer，权重不要低于 1.0。"
    for r in range(2, ROUNDS + 1):
        sc = scenario(r)
        view, protected = sc["rank"], sc["slow"]
        msgs = prompts.rank_messages(view)
        msgs = [dict(m) for m in msgs]
        msgs[0]["content"] = msgs[0]["content"] + "\n\n【上次复盘得到的经验】" + rule_text
        client = LLMClient()
        out = client.json_chat(msgs, max_tokens=300, temperature=0.0,
                               use_cache=False, tag="reflect:C:rank")
        weights, defer = validate_rank(out or {}, view)
        calls, tokens = snap(client)
        # 经验规则当护栏：命中「停站久且一件没送」的订单，不许延后、权重不低于 1.0
        task_order = {c["task"]: c["order"] for c in view["candidates"]}
        guard_hits = 0
        protected_by_rule = set()
        for o in view["orders"]:
            shipped_none = not any(float(v) > 0 for v in (o.get("shipped") or {}).values())
            if shipped_none and float(o.get("elapsed_s") or 0) >= 25.0:
                protected_by_rule.add(o["id"])
        for tid in list(defer):
            if task_order.get(tid) in protected_by_rule:
                defer.remove(tid)
                guard_hits += 1
        for oid in protected_by_rule:
            if weights.get(oid, 1.0) < 1.0:
                weights[oid] = 1.0
                guard_hits += 1
        ok = is_ok(weights, defer, view, protected)
        rows.append({"round": r, "arm": "C", "weights": weights, "defer": defer,
                     "ok": ok, "rework": 1 if guard_hits else 0, "guard_hits": guard_hits,
                     "conflicts": 0, "action": None, "calls": calls, "tokens": tokens})
    return rows


def summarize(rows):
    out = {}
    for arm in ("A", "B", "C"):
        rs = [x for x in rows if x["arm"] == arm]
        out[arm] = {
            "passed": sum(1 for x in rs if x["ok"]),
            "rounds": len(rs),
            "rework": sum(x["rework"] for x in rs),
            "conflicts": sum(x.get("conflicts", 0) for x in rs),
            "guard_hits": sum(x.get("guard_hits", 0) for x in rs),
            "calls": sum(x["calls"] for x in rs),
            "tokens": sum(x["tokens"] for x in rs),
            "calls_round2_4": sum(x["calls"] for x in rs if x["round"] >= 2),
            "tokens_round2_4": sum(x["tokens"] for x in rs if x["round"] >= 2),
        }
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--json", action="store_true")
    args = ap.parse_args()

    load_env()
    if not LLMClient().enabled:
        print("未配置 API Key，跳过真实实验。先复制 .env.example 为 .env 并填入 Key。")
        return

    rows = []
    rows += run_arm_a()
    rows += run_arm_b()
    rows += run_arm_c()
    summary = summarize(rows)

    if args.json:
        print(json.dumps({"rows": rows, "summary": summary}, ensure_ascii=False, indent=2))
        return

    for x in rows:
        print(f"{x['arm']} 第{x['round']}轮 calls={x['calls']} tokens={x['tokens']:>5} "
              f"defer={x['defer']} 返工={x['rework']} 达标={'是' if x['ok'] else '否'}")
    print("\n汇总：")
    names = {"A": "A 不复盘、无纠正", "B": "B 只兜底、不复盘", "C": "C 复盘"}
    for k in ("A", "B", "C"):
        s = summary[k]
        print(f"  {names[k]}: 达标 {s['passed']}/{s['rounds']}  仲裁纠错 {s['conflicts']} 次  "
              f"经验拦截 {s['guard_hits']} 次  调用 {s['calls']} 次  token {s['tokens']}  "
              f"(后 3 轮调用 {s['calls_round2_4']} 次 / token {s['tokens_round2_4']})")

    out = ROOT / "data" / "reflect_experiment.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps({"rows": rows, "summary": summary}, ensure_ascii=False, indent=2), encoding="utf-8")
    print(f"明细已写入 {out.relative_to(ROOT)}")


if __name__ == "__main__":
    main()

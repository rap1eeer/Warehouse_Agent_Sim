"""多 Agent 协同演示：角色、消息总线、冲突仲裁、终止条件。

不调用真实模型（用脚本化 LLM），随时可跑：
    python scripts/team_demo.py

真实模型版（需要 .env 里有 Key）：
    python run.py --multi-agent
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.team import ROLE_CARDS, Team           # noqa: E402


class ScriptedLLM:
    """按 tag 返回固定输出；不联网、不花钱，用于演示协议本身。"""
    enabled = True
    model = "scripted-demo"

    def json_chat(self, messages, max_tokens=0, tag="", **kw):
        if tag.endswith("parse"):
            return {"items": [{"sku": "A", "qty": 2}, {"sku": "B", "qty": 1}],
                    "priority": "normal", "note": "两件 A 一件 B"}
        if tag.endswith("rank"):
            return {"weights": {"#001": 1.0, "#002": 0.6}, "defer": ["T7"],
                    "reason": "先保障待派任务更多的订单"}
        if tag.endswith("fault"):
            return {"cause": "device_starvation", "action": "retry",
                    "confidence": 0.9, "reason": "工位还有缺口，库存足够，属于调度饿死"}
        return None

    def info(self):
        return {"model": self.model, "base": "scripted", "enabled": True, "stats": {}}


class _World:
    time = 20.0


class _Orch:
    w = _World()


class _Agent:
    orch = _Orch()


def rank_view():
    return {
        "orders": [
            {"id": "#001", "station": "S1", "elapsed_s": 12.0, "demand": {"A": 10},
             "shipped": {}, "shortage": {"A": 10}, "at_station": {}, "inbound": {},
             "pending_trips": 3},
            {"id": "#002", "station": "S2", "elapsed_s": 26.0, "demand": {"B": 5},
             "shipped": {}, "shortage": {"B": 5}, "at_station": {}, "inbound": {},
             "pending_trips": 1},
        ],
        "candidates": [
            {"task": "T7", "order": "#002", "rack": "R18", "items": {"B": 3},
             "distance_m": 33.0, "fills_shortage": True},
            {"task": "T8", "order": "#001", "rack": "R03", "items": {"A": 3},
             "distance_m": 11.0, "fills_shortage": True},
        ],
        "idle_shuttles": [{"id": "S1", "pos": [0.0, 0.0]}],
        "shuttle_count": 3,
    }


def fault_view():
    return {
        "order": {"id": "#002", "shipped": {}, "idle_since_s": 20.0},
        "station": {"buffer": {}, "bin": {}, "bin_capacity": 6, "arm_phase": "idle", "free_bays": 3},
        "progress": {"fill_ratio": 0.2, "shortfall": 5},
        "inventory_total": {"A": 10, "B": 9},
    }


def rule(title: str) -> None:
    print(f"\n{'─' * 66}\n{title}\n{'─' * 66}")


def show_advice(label: str, advice: dict) -> None:
    print(f"{label:<10} defer={advice['defer']}  weights={advice['weights']}  "
          f"conflicts={len(advice.get('conflicts', []))}")


def run_drill(collaborate: bool) -> dict:
    """同一冲突场景：诊断先判 #002 可救，再看调度建议会不会被纠正。"""
    team = Team(_Agent(), ScriptedLLM(), collaborate=collaborate)
    try:
        team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
        team.wait_idle(5.0)
        team.take_fault(fault_view(), "#002")
        team.suggest_rank(rank_view(), cooldown=0.0)
        team.wait_idle(5.0)
        return team.take_rank(rank_view())
    finally:
        team.stop()


def main() -> None:
    print("多 Agent 协同演示（脚本化模型，不调用 API）")

    rule("1. 角色与职责（每张角色卡 + 独立工作线程）")
    for role, card in ROLE_CARDS.items():
        print(f"  {role:<14} {card.split('】')[1].split('。')[0]}。")

    rule("2. 冲突场景：诊断判定 #002 可救（retry），调度想把 #002 延后")
    team = Team(_Agent(), ScriptedLLM(), collaborate=True)
    team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
    team.wait_idle(5.0)
    team.take_fault(fault_view(), "#002")
    team.suggest_rank(rank_view(), cooldown=0.0)
    team.wait_idle(5.0)
    team.take_rank(rank_view())
    for msg in team.blackboard.history():
        if msg["topic"] == "conflict":
            print(f"  [{msg['t']:5.1f}s] {msg['sender']:<14}→{msg['recipient']:<12} "
                  f"{msg['performative']:<9} {msg['payload']}")
    print("  受保护订单:", sorted(team.blackboard.protected_ids(20.0)))
    team.stop()

    rule("3. 对照：同一场景、同样调用次数，有/无协作")
    no_comm = run_drill(collaborate=False)
    team_arm = run_drill(collaborate=True)
    show_advice("无协作", no_comm)
    show_advice("有协作", team_arm)

    rule("4. 终止条件：调用预算耗尽 → 全部回退规则，仿真不等模型")
    team = Team(_Agent(), ScriptedLLM(), collaborate=True, max_calls=0)
    print("  parse() ->", team.parse({"sku_inventory": {"A": 1}, "command": "取 1 件 SKU-A"}))
    team.suggest_rank(rank_view(), cooldown=0.0)
    team.wait_idle(5.0)
    print("  take_rank() ->", team.take_rank(rank_view()))
    for msg in team.blackboard.history(topic="budget"):
        print(f"  [{msg['t']:5.1f}s] {msg['sender']} → {msg['recipient']}: {msg['payload']}")
    print("  stats:", json.dumps(team.stats, ensure_ascii=False))
    team.stop()

    rule("5. 统计口径（一个正常预算的 Team 实例）")
    fresh = Team(_Agent(), ScriptedLLM(), collaborate=True)
    info = fresh.info()
    print("  roles   :", info["roles"])
    print("  budget  :", info["budget"])
    print("  workers :", {r: w["stats"]["proposed"] for r, w in info["workers"].items()})
    fresh.stop()
    print("  结论：角色分工解决上下文过载与并行；仲裁解决角色冲突；预算/轮次/TTL 保证协作不会失控。")


if __name__ == "__main__":
    main()

"""多 Agent 协同层：角色分工、冲突仲裁、终止条件与消融对照。"""

from __future__ import annotations

import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.agent import WarehouseAgent          # noqa: E402
from agent.team import Team                     # noqa: E402
from sim.world import World                     # noqa: E402


class FakeLLM:
    """按 tag 返回脚本化输出，不联网。"""
    enabled = True
    model = "fake-team-model"

    def __init__(self, responses=None):
        self.responses = responses or {}
        self.calls = []

    def json_chat(self, messages, max_tokens=0, tag="", **kw):
        self.calls.append(tag)
        return self.responses.get(tag)

    def info(self):
        return {"model": self.model, "base": "fake", "enabled": True,
                "stats": {"calls": len(self.calls), "total_tokens": 0}}


class StubWorld:
    time = 20.0


class StubOrch:
    w = StubWorld()


class StubAgent:
    orch = StubOrch()


def rank_view():
    return {
        "orders": [{"id": "#001", "station": "S1"}, {"id": "#002", "station": "S2"}],
        "candidates": [
            {"task": "T7", "order": "#002", "rack": "R01", "items": {"A": 1},
             "distance_m": 10.0, "fills_shortage": True},
            {"task": "T8", "order": "#001", "rack": "R02", "items": {"B": 1},
             "distance_m": 12.0, "fills_shortage": True},
        ],
        "idle_shuttles": [{"id": "S1", "pos": [0, 0]}],
        "shuttle_count": 3,
    }


def fault_view(order_id="#002"):
    return {
        "order": {"id": order_id, "shipped": {}, "idle_since_s": 20.0},
        "station": {"buffer": {}, "bin": {}, "bin_capacity": 6, "arm_phase": "idle", "free_bays": 3},
        "progress": {"fill_ratio": 0.2, "shortfall": 8},
        "inventory_total": {"A": 10, "B": 10},
    }


class TeamProtocolTests(unittest.TestCase):
    def make_team(self, collaborate=True, max_calls=50, responses=None, arbiter_mode="rule"):
        llm = FakeLLM(responses or {
            "team:dispatcher:rank": {
                "weights": {"#001": 1.0, "#002": 0.6},
                "defer": ["T7"],
                "reason": "先保障任务更少的订单",
            },
            "team:diagnostician:fault": {
                "cause": "device_starvation", "action": "retry",
                "confidence": 0.9, "reason": "工位仍有缺口、库存足够",
            },
            "team:intake:parse": {
                "items": [{"sku": "A", "qty": 2}, {"sku": "B", "qty": 1}],
                "priority": "normal", "note": "两件A一件B",
            },
        })
        team = Team(StubAgent(), llm, collaborate=collaborate,
                    max_calls=max_calls, result_ttl=6.0, arbiter_mode=arbiter_mode)
        self.addCleanup(team.stop)
        return team, llm

    def test_intake_role_parses_and_validates(self):
        team, _ = self.make_team()
        view = {"sku_inventory": {"A": 10, "B": 10}, "command": "取 2 件 SKU-A 和 1 件 SKU-B"}
        got = team.parse(view)
        self.assertEqual(got["req"], {"A": 2, "B": 1})
        self.assertEqual(got["source"], "多 Agent·接单")
        self.assertEqual(team.stats["parse_ok"], 1)
        msgs = team.blackboard.history(topic="d1.parse")
        self.assertEqual(msgs[-1]["performative"], "propose")
        self.assertEqual(msgs[-1]["sender"], "intake")

    def test_diagnosis_protection_blocks_defer(self):
        team, _ = self.make_team()
        team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        verdict = team.take_fault(fault_view(), "#002")
        self.assertEqual(verdict["action"], "retry")
        self.assertIn("#002", team.blackboard.protected_ids(20.0))

        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        advice = team.take_rank(rank_view())
        # 仲裁：T7 从 defer 移除，#002 权重从 0.6 复位到 1.0
        self.assertNotIn("T7", advice["defer"])
        self.assertGreaterEqual(advice["weights"].get("#002", 1.0), 1.0)
        self.assertTrue(advice["conflicts"])
        self.assertGreaterEqual(team.stats["conflicts_resolved"], 1)
        kinds = {(m["sender"], m["performative"]) for m in team.blackboard.history(topic="conflict")}
        self.assertIn(("diagnostician", "challenge"), kinds)
        self.assertIn(("arbiter", "verdict"), kinds)

    def test_llm_arbiter_sees_both_sides_and_verdict_applied(self):
        team, llm = self.make_team(arbiter_mode="llm", responses={
            "team:dispatcher:rank": {
                "weights": {"#001": 1.0, "#002": 0.6}, "defer": ["T7"],
                "reason": "先保障任务更少的订单",
            },
            "team:diagnostician:fault": {
                "cause": "device_starvation", "action": "retry",
                "confidence": 0.9, "reason": "工位仍有缺口、库存足够",
            },
            "team:arbiter:conflict": {
                "weights": {"#001": 1.4, "#002": 1.0}, "defer": [],
                "verdict": "override", "reason": "#002 可救，T7 不延后，权重保底 1.0",
            },
        })
        team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        team.take_fault(fault_view(), "#002")
        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        advice = team.take_rank(rank_view())

        self.assertIn("team:arbiter:conflict", llm.calls)
        self.assertEqual(team.stats["arbiter_calls"], 1)
        self.assertEqual(advice["defer"], [])
        self.assertAlmostEqual(advice["weights"]["#002"], 1.0)
        self.assertAlmostEqual(advice["weights"]["#001"], 1.4)
        self.assertEqual(advice["arbiter"]["mode"], "llm")
        verdicts = [m for m in team.blackboard.history(topic="conflict")
                    if m["performative"] == "verdict"]
        self.assertTrue(verdicts and verdicts[-1]["sender"] == "arbiter")
        self.assertEqual(verdicts[-1]["payload"].get("arbiter"), "llm")

    def test_llm_arbiter_output_is_guarded_by_rules(self):
        # 模型仲裁自己违反硬规则（仍延后 T7、把可救单压到 0.6）→ 规则闸门必须拉回
        team, _ = self.make_team(arbiter_mode="llm", responses={
            "team:dispatcher:rank": {
                "weights": {"#001": 1.0, "#002": 0.6}, "defer": ["T7"],
                "reason": "先保障任务更少的订单",
            },
            "team:diagnostician:fault": {
                "cause": "device_starvation", "action": "retry",
                "confidence": 0.9, "reason": "工位仍有缺口、库存足够",
            },
            "team:arbiter:conflict": {
                "weights": {"#002": 0.6}, "defer": ["T7"],
                "verdict": "override", "reason": "模型自己违规的裁决",
            },
        })
        team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        team.take_fault(fault_view(), "#002")
        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        advice = team.take_rank(rank_view())
        self.assertNotIn("T7", advice["defer"])
        self.assertGreaterEqual(advice["weights"].get("#002", 1.0), 1.0)
        self.assertGreaterEqual(team.stats["arbiter_rule_fixes"], 2)

    def test_llm_arbiter_invalid_output_falls_back_to_rules(self):
        team, llm = self.make_team(arbiter_mode="llm", responses={
            "team:dispatcher:rank": {
                "weights": {"#001": 1.0, "#002": 0.6}, "defer": ["T7"],
                "reason": "先保障任务更少的订单",
            },
            "team:diagnostician:fault": {
                "cause": "device_starvation", "action": "retry",
                "confidence": 0.9, "reason": "工位仍有缺口、库存足够",
            },
            # 故意不给 team:arbiter:conflict 的响应 → FakeLLM 返回 None
        })
        team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        team.take_fault(fault_view(), "#002")
        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        advice = team.take_rank(rank_view())
        self.assertIn("team:arbiter:conflict", llm.calls)
        self.assertEqual(team.stats["arbiter_fallbacks"], 1)
        self.assertNotIn("T7", advice["defer"])
        self.assertGreaterEqual(advice["weights"].get("#002", 1.0), 1.0)
        verdicts = [m for m in team.blackboard.history(topic="conflict")
                    if m["performative"] == "verdict"]
        self.assertEqual(verdicts[-1]["payload"].get("verdict"), "rule_fallback")

    def test_ablation_without_collaboration_leaves_advice_untouched(self):
        team, _ = self.make_team(collaborate=False)
        team.suggest_fault(fault_view(), [], "#002", cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        team.take_fault(fault_view(), "#002")
        self.assertEqual(team.blackboard.protected_ids(20.0), set())

        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        advice = team.take_rank(rank_view())
        self.assertIn("T7", advice["defer"])
        self.assertAlmostEqual(advice["weights"]["#002"], 0.6)
        self.assertEqual(team.stats["conflicts_resolved"], 0)

    def test_budget_exhaustion_falls_back(self):
        team, _ = self.make_team(max_calls=0)
        view = {"sku_inventory": {"A": 10}, "command": "取 1 件 SKU-A"}
        self.assertIsNone(team.parse(view))          # 同步角色直接回退
        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        self.assertIsNone(team.take_rank(rank_view()))  # 无建议 → 执行层走规则
        msgs = team.blackboard.history(topic="budget")
        self.assertTrue(msgs)
        self.assertEqual(msgs[-1]["performative"], "inform")
        self.assertEqual(team.info()["budget"]["max_calls"], 0)

    def test_result_ttl_expires_stale_suggestion(self):
        team, _ = self.make_team()
        team.result_ttl = 0.0
        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        self.assertIsNone(team.take_rank(rank_view()))
        self.assertGreaterEqual(team.workers["dispatcher"].stats["dropped_expired"], 1)

    def test_invalid_rank_output_is_rejected(self):
        team, _ = self.make_team(responses={
            "team:dispatcher:rank": {"weights": {"#999": 5.0}, "defer": ["NOPE"], "reason": "?"},
        })
        team.suggest_rank(rank_view(), cooldown=0.0)
        self.assertTrue(team.wait_idle(5.0))
        self.assertIsNone(team.take_rank(rank_view()))
        self.assertEqual(team.stats["rank_used"], 0)


class TeamAgentSmokeTest(unittest.TestCase):
    def test_warehouse_agent_runs_with_team_mode(self):
        llm = FakeLLM({
            "team:intake:parse": {"items": [{"sku": "A", "qty": 1}], "priority": "normal", "note": ""},
        })
        world = World(seed=7)
        agent = WarehouseAgent(world, llm, db_path=":memory:", team_mode=True)
        self.assertTrue(agent.info()["team_mode"])
        res = agent.orch.submit("取 1 件 SKU-A")
        self.assertTrue(res.get("ok"))
        for _ in range(60 * 40):
            world.step(1 / 60)
            agent.orch.tick()
            if agent.orch.stats["done"] >= 1:
                break
        self.assertEqual(agent.orch.stats["done"], 1)
        info = agent.info()
        self.assertEqual(info["team"]["mode"], "multi")
        self.assertEqual(info["team"]["roles"], ["intake", "dispatcher", "diagnostician"])
        agent.shutdown()


if __name__ == "__main__":
    unittest.main()

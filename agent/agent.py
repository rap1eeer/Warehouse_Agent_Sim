"""仓库调度 Agent：把感知、记忆、模型决策和规则执行串成一个闭环。

    ┌────────── 感知 perceive ──────────┐
    │  世界状态 → 按决策点裁剪的视图      │
    └───────────────┬──────────────────┘
                    ▼
    ┌────────── 记忆 MemoryStack ───────┐
    │  M0 帧差 / M1 订单上下文           │
    │  M2 历史结局 / M3 世界事实 / M4 统计│
    └───────────────┬──────────────────┘
                    ▼
    ┌────────── 决策 Advisor（大模型）──┐
    │  D1 语义解析（同步，用户在等）      │
    │  D2 派工权重（异步，争抢运力时）    │
    │  D3 异常归因（异步，订单停滞时）    │
    └───────────────┬──────────────────┘
                    ▼
    ┌────────── 执行 Orchestrator（规则）┐
    │  代价矩阵配对 / 状态机推进 / 对账   │
    └──────────────────────────────────┘

三条铁律（答辩时可以直接讲）：
  1. **模型提议，规则验证**：模型输出必须过白名单与值域校验，越界即丢弃
  2. **决策异步，执行不等**：模型慢不阻塞仿真，未到达的建议不采纳
  3. **建议带键，过期作废**：候选集合变了，旧建议立即失效（M0 的用途之一）
"""

from __future__ import annotations

from typing import Dict, List, Optional

from sim.world import SKUS, World

from . import perceive
from .advisor import Advisor
from .llm import LLMClient
from .memory import MemoryStack
from .orchestrator import Orchestrator


class WarehouseAgent:
    #: 订单静止多久开始怀疑「卡住了」并向模型求证（仿真秒）
    #: 与 Orchestrator.REPAIR_GRACE=14s 配合：10s 触发归因、14s 才允许规则中止，
    #: 中间这 4s 就是留给模型往返（1–3s）的窗口 —— 先问再判，不抢跑。
    FAULT_IDLE = 10.0
    #: 两次归因请求之间的最小间隔：防止一单卡住就每帧追问，烧 token 还扰动判断
    FAULT_GAP = 6.0
    #: 两次派工咨询之间的最小间隔：派工权重不需要毫秒级新鲜度，3s 足够
    RANK_GAP = 3.0

    def __init__(self, world: World, llm: Optional[LLMClient] = None):
        self.world = world
        self.llm = llm
        self.memory = MemoryStack()
        self.advisor: Optional[Advisor] = (
            Advisor(llm, list(SKUS)) if (llm is not None and llm.enabled) else None
        )
        self.orch = Orchestrator(world, self)
        self._last_rank = -999.0
        self._last_fault: Dict[str, float] = {}
        self._votes: Dict[str, Dict[str, int]] = {}
        self.decisions: List[dict] = []

    # ------------------------------------------------------------------ 生命周期

    @property
    def enabled(self) -> bool:
        return self.advisor is not None

    def frame(self, world: World, orch) -> None:
        """每帧一次：M0 瞬时观测（只留两帧）。"""
        self.memory.observe(world, orch)

    # ------------------------------------------------------------------ D1 解析

    def understand(self, text: str, world: World) -> Optional[dict]:
        """同步问模型：一句话 → 结构化需求。失败返回 None，调用方退回规则解析。"""
        if self.advisor is None:
            return None
        view = perceive.command_view(world, text)
        got = self.advisor.parse(view)
        if not got:
            self.orch.think("大模型解析失败，改用规则解析", "warn") if self.orch else None
            return None
        self.decisions.append(
            {
                "t": round(world.time, 2),
                "kind": "parse",
                "req": got["req"],
                "priority": got["priority"],
                "reason": got["note"],
            }
        )
        return {
            "req": got["req"],
            "source": f"大模型解析（{self.llm.model}）",
            "priority": got["priority"],
            "note": got["note"],
        }

    # ------------------------------------------------------------------ 订单挂钩

    def bind(self, order: dict, world: World) -> None:
        self.memory.bind(order)

    def observe(self, order: dict, world: World) -> None:
        """每帧每个订单调用一次：更新工作记忆，必要时提前发起归因。"""
        self.memory.touch(order)
        if self.advisor is None:
            return
        idle = order.get("idle_s", 0.0)
        if idle < self.FAULT_IDLE:
            return
        if world.time - self._last_fault.get(order["id"], -999.0) < self.FAULT_GAP:
            return
        self._last_fault[order["id"]] = world.time
        view = perceive.fault_view(world, self.orch, order)
        self.advisor.suggest_fault(
            view, self.memory.similar_failures(order["req"]), order["id"], cooldown=0.0
        )

    def on_trip(self, seconds: float, items: Dict[str, int]) -> None:
        self.memory.observe_trip(seconds, items)

    def close(self, order: dict, world: World) -> None:
        status = order.get("status")
        if status == "done" and not order.get("reason"):
            self.memory.observe_cycle(order.get("elapsed", 0.0))
        self.memory.record_episode(order)
        self.memory.drop(order["id"])
        self._last_fault.pop(order["id"], None)
        self._votes.pop(order["id"], None)

    # ------------------------------------------------------------------ D2 派工

    def dispatch_advice(self, meta: List[dict], orch) -> Optional[dict]:
        """运力不足时才问模型：谁先谁后。车够用就别浪费 token。

        触发条件写在代码里而不是提示词里：待派任务数 > 空闲车数才算「有取舍」；
        车比任务多时任何排序都不影响结果，问了也是白问。
        """
        if self.advisor is None or not meta:
            return None
        idle = len([s for s in orch.w.shuttles if s.phase in ("idle", "parking")])
        if len(meta) <= idle:
            return None                       # 任务比车少，不存在取舍

        view = perceive.dispatch_view(orch.w, orch, meta)
        view.update(self.memory.context_for_dispatch())
        # M3 语义记忆：库存事实表（指纹变了才重建），给模型一个"还有多少货"的全景
        view["inventory_total"] = self.memory.facts(orch.w)["sku_total"]

        got = self.advisor.take_rank(view)
        if got is not None:
            self.decisions.append(
                {
                    "t": round(orch.w.time, 2),
                    "kind": "rank",
                    "weights": got["weights"],
                    "defer": got["defer"],
                    "reason": got["reason"],
                }
            )
            return got

        if orch.w.time - self._last_rank >= self.RANK_GAP:
            self._last_rank = orch.w.time
            self.advisor.suggest_rank(view, cooldown=0.0)
        return None

    # ------------------------------------------------------------------ D3 归因

    def diagnose(self, order: dict, orch) -> Optional[dict]:
        """订单停滞时给出归因与处置动作。

        「中止」是高影响动作，加一道闸门：置信度不够就要求连续两次同因，
        否则先降级成重排 —— 宁可多花一趟车，也别把能完成的单砍掉。
        """
        if self.advisor is None:
            return None

        view = perceive.fault_view(orch.w, orch, order)
        got = self.advisor.take_fault(view, order["id"])
        if got is None:
            self.advisor.suggest_fault(
                view,
                self.memory.similar_failures(order["req"]),
                order["id"],
                cooldown=0.0,
            )
            return None

        cause = got["cause"]
        votes = self._votes.setdefault(order["id"], {})
        votes[cause] = votes.get(cause, 0) + 1

        # 托底闸门（对应 Orchestrator._try_repair 的 4 档）：
        # 「中止」是唯一不可逆的动作，所以加双保险 —— 置信度 <0.85 且同一原因
        # 还没连续出现两次时，先降级成 replan。宁可多花一趟车，也不砍能做完的单。
        if got["action"] == "abort" and got["confidence"] < 0.85 and votes[cause] < 2:
            action = "replan"
            reason = f"{got['reason']}（中止置信度不足，先重排）"
        else:
            action = got["action"]
            reason = got["reason"]

        self.memory.note_repair(order["id"], action, reason, orch.w.time)
        self.decisions.append(
            {
                "t": round(orch.w.time, 2),
                "kind": "fault",
                "order": order["id"],
                "cause": cause,
                "action": action,
                "confidence": got["confidence"],
                "reason": reason,
            }
        )
        return {
            "cause": cause,
            "action": action,
            "confidence": got["confidence"],
            "reason": reason,
        }

    # ------------------------------------------------------------------ 信息

    def info(self) -> dict:
        data = {
            "enabled": self.enabled,
            "model": self.llm.model if self.llm else None,
            "memory": self.memory.summary(),
            "decisions": self.decisions[-6:],
            "decision_count": len(self.decisions),
        }
        if self.llm is not None:
            data["llm"] = self.llm.info()
        if self.advisor is not None:
            data["advisor"] = self.advisor.info()
        return data

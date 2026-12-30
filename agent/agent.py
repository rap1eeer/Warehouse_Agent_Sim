"""仓库调度 Agent：把感知、记忆、模型决策和规则执行串成一个闭环。

    ┌────────── 感知 perceive ──────────┐
    │  世界状态 → 按决策点裁剪的视图      │
    └───────────────┬──────────────────┘
                    ▼
    ┌────────── 记忆 MemoryStack ───────┐
    │  短时：当前订单与最近观察 / RAM     │
    │  长时：事实与历史 / SQLite        │
    │  超长期：经独立样本验证的耗时经验   │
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
  3. **建议带键，过期作废**：候选集合变了，旧建议立即失效
"""

from __future__ import annotations

from typing import Dict, List, Optional

from sim.world import SKUS, World

from . import perceive
from .advisor import Advisor
from .llm import LLMClient
from .memory import MemoryStack
from .orchestrator import Orchestrator
from .team import Team


class WarehouseAgent:
    #: 订单静止多久开始怀疑「卡住了」并向模型求证（仿真秒）
    #: 与 Orchestrator.REPAIR_GRACE=14s 配合：10s 触发归因、14s 才允许规则中止，
    #: 中间这 4s 就是留给模型往返（1–3s）的窗口 —— 先问再判，不抢跑。
    FAULT_IDLE = 10.0
    #: 两次归因请求之间的最小间隔：防止一单卡住就每帧追问，烧 token 还扰动判断
    FAULT_GAP = 6.0
    #: 两次派工咨询之间的最小间隔：派工权重不需要毫秒级新鲜度，3s 足够
    RANK_GAP = 3.0

    def __init__(self, world: World, llm: Optional[LLMClient] = None, db_path=None,
                 memory_enabled=True, team_mode: bool = False):
        self.world = world
        self.llm = llm
        self.memory = MemoryStack(world, db_path, memory_enabled)
        # 先建 Orch，再把「决策内核」挂上去：advisor 可以是单 Agent（Advisor），
        # 也可以是多 Agent 协同层（Team）—— 两者接口相同，执行层无感知。
        self.orch = Orchestrator(world, self)
        self.team: Optional[Team] = None
        self.advisor: Optional[Advisor] = None
        if llm is not None and llm.enabled:
            if team_mode:
                # 仲裁默认走「模型裁决 + 规则闸门」：有冲突才多调一次模型；
                # 模型输出违规或失败时仍由规则兜底（安全 > 完整交付 > 吞吐）。
                self.team = Team(self, llm, arbiter_mode="llm")
                self.advisor = self.team          # duck typing：同一套 parse/rank/fault 接口
            else:
                self.advisor = Advisor(llm, list(SKUS))
        self._last_rank = -999.0
        self._last_fault: Dict[str, float] = {}
        self._votes: Dict[str, Dict[str, int]] = {}
        self.decisions: List[dict] = []

    # ------------------------------------------------------------------ 生命周期

    @property
    def enabled(self) -> bool:
        return self.advisor is not None

    def frame(self, world: World, orch) -> None:
        """短时记忆每帧一次，只留最近两帧，不写数据库。"""
        self.memory.observe(world, orch)

    # ------------------------------------------------------------------ D1 解析

    def understand(self, text: str, world: World) -> Optional[dict]:
        """同步问模型：一句话 → 结构化需求。失败返回 None，调用方退回规则解析。"""
        if self.advisor is None:
            return None
        view = perceive.command_view(world, text)
        view['memory_context'] = self.memory.context('parse', delivery='synchronous_llm_call')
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
        if not self.orch._stalled(order):
            # 运输/拣货/送箱可能超过10秒，阶段未变不等于卡住。
            # 只在执行器确认没有继续交付路径时咨询D3，避免付费诊断正常作业。
            return
        if world.time - self._last_fault.get(order["id"], -999.0) < self.FAULT_GAP:
            return
        self._last_fault[order["id"]] = world.time
        view = perceive.fault_view(world, self.orch, order)
        view['memory_context'] = self.memory.context('fault', order, delivery='prepared')
        queued = self.advisor.suggest_fault(view, [], order['id'], cooldown=0.0)
        self.memory.mark_delivery(1, 'queued_for_llm' if queued else 'not_queued')

    def on_trip(self, seconds: float, items: Dict[str, int], order=None) -> None:
        if order is not None:
            order.setdefault('_trip_samples', []).append({'seconds': seconds, 'items': dict(items)})

    def close(self, order: dict, world: World) -> None:
        self.memory.record_episode(order)
        self.memory.drop(order["id"])
        self._last_fault.pop(order["id"], None)
        self._votes.pop(order["id"], None)
        if self.team is not None:
            self.team.on_close(order["id"])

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
        # 实时库存从World读取，稳定知识和经验才从数据库读取。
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
                    "role": "dispatcher" if self.team is not None else "single",
                    "conflicts": got.get("conflicts", []),
                }
            )
            return got

        if orch.w.time - self._last_rank >= self.RANK_GAP:
            self._last_rank = orch.w.time
            view['memory_context'] = [self.memory.context('rank', o, delivery='prepared') for o in orch.orders[:2]]
            queued = self.advisor.suggest_rank(view, cooldown=0.0)
            self.memory.mark_delivery(len(view['memory_context']), 'queued_for_llm' if queued else 'not_queued')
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
            # observe()负责每6秒节流提交，避免这里每一帧反复检索数据库。
            return None

        cause = got["cause"]
        previous = self._votes.get(order['id'], {})
        votes = {cause: previous.get(cause, 0) + 1}
        self._votes[order['id']] = votes  # 原因变了就断开连续计数

        # 托底闸门（对应 Orchestrator._try_repair 的 4 档）：
        # 「中止」是唯一不可逆的动作，所以加双保险 —— 置信度 <0.85 且同一原因
        # 还没连续出现两次时，先降级成 replan。宁可多花一趟车，也不砍能做完的单。
        if got["action"] == "abort" and got["confidence"] < 0.85 and votes[cause] < 2:
            action = "replan"
            reason = f"{got['reason']}（中止置信度不足，先重排）"
        else:
            action = got["action"]
            reason = got["reason"]

        order['_diagnosis'] = dict(got)  # 模型猜测，不能冒充已经确认的原因
        self.decisions.append(
            {
                "t": round(orch.w.time, 2),
                "kind": "fault",
                "order": order["id"],
                "cause": cause,
                "action": action,
                "confidence": got["confidence"],
                "reason": reason,
                "role": "diagnostician" if self.team is not None else "single",
                "conflicts": got.get("conflicts", []),
            }
        )
        return {
            "cause": cause,
            "action": action,
            "confidence": got["confidence"],
            "reason": reason,
        }

    def shutdown(self, reason='程序正常退出'):
        for order in list(self.orch.orders):
            order.update(status='interrupted', reason=reason,
                         elapsed=round(self.world.time-order['started'], 2))
            self.close(order, self.world)
        if self.advisor is not None:
            self.advisor.stop()
        self.memory.close()

    # ------------------------------------------------------------------ 信息

    def info(self) -> dict:
        data = {
            "enabled": self.enabled,
            "model": self.llm.model if self.llm else None,
            "memory": self.memory.summary(),
            "decisions": self.decisions[-6:],
            "decision_count": len(self.decisions),
            "team_mode": self.team is not None,
        }
        if self.llm is not None:
            data["llm"] = self.llm.info()
        if self.advisor is not None:
            data["advisor"] = self.advisor.info()
        if self.team is not None:
            data["team"] = self.team.info()
        return data

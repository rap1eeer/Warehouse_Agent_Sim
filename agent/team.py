"""多 Agent 协同层（第八章讨论）：角色分工 + 黑板/消息总线 + 冲突仲裁 + 终止条件。

为什么拆角色
────────────
单 Agent 是「一个大脑戴三顶帽子」：D1/D2/D3 共用一个上下文、一个工作线程、
一份系统提示。它在本项目里已经能跑，但有三处结构性毛病：
  · 角色冲突：调度要「全局吞吐/公平」，诊断要「单笔完整交付」，两者对同一单
    会给出相反的优先级，一个 prompt 里没有机制让它们互相制约；
  · 上下文过载：派工视图里有库存、缺口、候选任务，诊断视图里有修复史、相似
    失败、近 8 条日志——全塞给一个模型，越到后面越容易遗漏关键约束；
  · 并行需求：一个队列一个线程，D2 和 D3 只能排队，诊断慢会堵住派工。
所以本层把三件事分开：

    角色          职责                              目标           对应决策
    ─────────────────────────────────────────────────────────────────────
    intake        用户一句话 → 结构化需求           承诺边界       D1（同步）
    dispatcher    运力不足时决定先保障谁             全局吞吐/公平  D2（异步）
    diagnostician 订单停滞时定因、给处置             单笔完整交付   D3（异步）
    arbiter       校验 / 冲突裁决 / 预算与时限终止   系统一致性     模型裁决 + 规则闸门

与单 Agent 的关系
────────────────
`Team` 实现与 `Advisor` 相同的接口（parse / suggest_rank / take_rank /
suggest_fault / take_fault / info / stop / wait_idle），因此
`WarehouseAgent(..., team_mode=True)` 只换这一颗「决策内核」，执行层
Orchestrator 一行不改。`--multi-agent` 打开多 Agent，默认仍是单 Agent，
天然形成对照实验的两组。

通信协议（结构化，不自由聊天）
────────────────────────────
  · 每条消息是一个信封（Message）：谁发给谁、主题、动作、轮次、证据、置信度；
  · performative ∈ {propose, challenge, verdict, inform}，模型不能自定义；
  · topic ∈ {d1.parse, d2.dispatch, d3.diagnose, conflict, budget}；
  · 黑板 Blackboard 保存最近消息、受保护订单、上一轮派工建议；
  · 仲裁器只读黑板，不改世界。

最容易冲突的两个角色：dispatcher vs diagnostician
────────────────────────────────────────────────
· 诊断判定某单「可救」（action ∈ {retry, replan}）→ 该单进入保护名单；
· 此时调度若仍把它放进 defer 或把权重压到 1.0 以下 → 仲裁器覆盖调度建议，
  发 challenge + verdict 两条消息，记一次 conflict；
· 反向：诊断得出「可救」结论时，若上一轮调度正延后/压低这单，也发 challenge，
  下一轮派工将恢复该单权重。
一条硬约束：**安全 > 完整交付 > 吞吐**。冲突里诊断的「可救」证据优先于调度排序；
但诊断提出 degrade/abort（放弃完整交付）时，必须已有置信度闸门与库存证据，
仲裁器不允许它越过 agent.diagnose 的现有门槛。

终止条件（工程核心，四道）
──────────────────────────
  1. 结果 TTL：异步建议超过 result_ttl 秒即作废（与「键失效」互为双保险）；
  2. 轮次上限：同一决策的冲突仲裁超过 max_rounds 轮 → 回退保守规则（权重 1.0、
     不允许 defer 受保护订单）；
  3. 调用预算：max_calls 次模型调用用尽 → 广播 budget 消息，之后全部回退规则；
  4. 静默：wait_idle() 等所有角色在途请求结束（只给实验做屏障，不阻塞仿真）。
订单级 300 秒硬超时、修复 >3 次止损仍在 Orchestrator，不在这里重复。
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from collections import deque
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Set, Tuple

from sim.world import SKUS

from . import prompts
from .advisor import FAULT_ACTION, FAULT_CAUSE, PARSE_PRIORITY

#: 三个会调模型的后台角色；arbiter 在 arbiter_mode="llm" 时冲突才调一次模型
ROLES = ("intake", "dispatcher", "diagnostician")

#: 角色卡：拼在原系统提示最前面。只讲职责边界，不改输出格式。
ROLE_CARDS = {
    "intake": (
        "【你的角色：接单 Agent】你只负责把用户命令转成结构化需求。"
        "你守住承诺边界（SKU 白名单、件数上限），不参与派车，也不诊断故障。"
    ),
    "dispatcher": (
        "【你的角色：调度 Agent】你只负责运力不足时的排序：给订单权重、点名延后任务。"
        "目标是全仓吞吐与订单间公平，不是某一单的完整交付。"
        "你不判断故障根因，也看不到诊断结论之外的执行细节。"
    ),
    "diagnostician": (
        "【你的角色：诊断 Agent】你只负责判断某单为什么停住、给出处置动作。"
        "目标是单笔订单的完整交付与根因准确；只有确实无解时才建议降级/中止。"
        "你不参与全局派工排序。"
    ),
    "arbiter": (
        "【你的角色：仲裁 Agent】你只负责在调度与诊断冲突时做最终裁决："
        "根据双方给出的真实建议、诊断证据和团队规则（安全 > 完整交付 > 吞吐）"
        "给出最终权重与延后名单。你不重新诊断、不重新派车，只做最小必要修正。"
    ),
}


@dataclass
class Message:
    """黑板/消息总线上的一条结构化信封。"""
    seq: int
    t: float                      # 仿真时间
    wall: float                   # 真实时间（算时延/预算用）
    sender: str
    recipient: str
    performative: str             # propose / challenge / verdict / inform
    topic: str
    subject: str = ""
    round: int = 0
    payload: dict = field(default_factory=dict)
    confidence: float = 1.0

    def to_dict(self) -> dict:
        return {
            "seq": self.seq, "t": round(self.t, 2), "wall": round(self.wall, 3),
            "sender": self.sender, "recipient": self.recipient,
            "performative": self.performative, "topic": self.topic,
            "subject": self.subject, "round": self.round,
            "payload": self.payload, "confidence": round(self.confidence, 2),
        }


class Blackboard:
    """共享黑板：消息日志 + 受保护订单 + 上一轮派工建议。

    所有读写都在锁内完成；消息有条数上限，不会随运行时间膨胀。
    """

    def __init__(self, capacity: int = 240):
        self._lock = threading.Lock()
        self._messages: deque = deque(maxlen=capacity)
        self._seq = 0
        self._protected: Dict[str, dict] = {}
        self._last_rank: Optional[dict] = None

    # ---------------- 消息 ----------------

    def publish(self, sender: str, recipient: str, performative: str, topic: str,
                subject: str = "", payload: Optional[dict] = None,
                confidence: float = 1.0, t: float = 0.0, round_: int = 0) -> Message:
        with self._lock:
            self._seq += 1
            msg = Message(
                seq=self._seq, t=t, wall=time.time(), sender=sender,
                recipient=recipient, performative=performative, topic=topic,
                subject=subject, round=round_, payload=dict(payload or {}),
                confidence=confidence,
            )
            self._messages.append(msg)
        return msg

    def history(self, limit: Optional[int] = None, topic: Optional[str] = None) -> List[dict]:
        with self._lock:
            msgs = list(self._messages)
        if topic:
            msgs = [m for m in msgs if m.topic == topic]
        if limit:
            msgs = msgs[-limit:]
        return [m.to_dict() for m in msgs]

    def count(self, performative: Optional[str] = None) -> int:
        with self._lock:
            if performative is None:
                return len(self._messages)
            return sum(1 for m in self._messages if m.performative == performative)

    # ---------------- 受保护订单（诊断判定「可救」） ----------------

    def protect(self, order_id: str, action: str, cause: str, until: float,
                confidence: Optional[float] = None, reason: str = "") -> None:
        with self._lock:
            self._protected[order_id] = {
                "action": action, "cause": cause, "until": until,
                "confidence": confidence, "reason": reason,
            }

    def release(self, order_id: str) -> None:
        with self._lock:
            self._protected.pop(order_id, None)

    def protected_ids(self, now: float) -> Set[str]:
        with self._lock:
            return {oid for oid, p in self._protected.items() if p["until"] >= now}

    def protected_snapshot(self, now: float) -> Dict[str, dict]:
        with self._lock:
            return {oid: dict(p) for oid, p in self._protected.items() if p["until"] >= now}

    # ---------------- 上一轮派工建议（供诊断侧反问） ----------------

    def remember_rank(self, advice: dict, task_order: Dict[str, str]) -> None:
        with self._lock:
            self._last_rank = {
                "weights": dict(advice.get("weights") or {}),
                "defer": list(advice.get("defer") or []),
                "task_order": dict(task_order),
                "t": time.time(),
            }

    def last_rank(self, max_age: float = 30.0) -> Optional[dict]:
        with self._lock:
            if self._last_rank is None:
                return None
            if time.time() - self._last_rank["t"] > max_age:
                return None
            return {
                "weights": dict(self._last_rank["weights"]),
                "defer": list(self._last_rank["defer"]),
                "task_order": dict(self._last_rank["task_order"]),
            }


class RoleWorker(threading.Thread):
    """每个角色一个独立队列 + 独立线程 —— 这是「并行需求」的落点。

    与 Advisor 的单 worker 不同：dispatcher 的派工请求和 diagnostician 的
    归因请求可以在各自线程同时跑，慢的诊断不会堵住派工。三个角色共享同一个
    LLMClient（其内部有锁与缓存），但队列、inflight、冷却、结果互不干扰。
    """

    def __init__(self, team: "Team", role: str):
        super().__init__(name=f"team-{role}", daemon=True)
        self.team = team
        self.role = role
        self.q: "queue.Queue[dict]" = queue.Queue(maxsize=16)
        self._lock = threading.Lock()
        self._results: Dict[str, dict] = {}
        self._inflight: Dict[str, str] = {}
        self._seen: Dict[str, float] = {}
        self._stop = threading.Event()
        self.stats = {
            "proposed": 0, "used": 0, "invalid": 0,
            "dropped_stale": 0, "dropped_expired": 0, "llm_failed": 0,
        }
        self.start()

    # ------------------------------------------------------------------ 线程

    def run(self) -> None:
        while not self._stop.is_set():
            try:
                job = self.q.get(timeout=0.2)
            except queue.Empty:
                continue
            kind, key = job["kind"], job["key"]
            data = None
            if self.team._budget_take():
                try:
                    data = self.team.llm.json_chat(
                        job["messages"], max_tokens=job["max_tokens"],
                        tag=f"team:{self.role}:{kind}",
                    )
                except Exception:      # 模型层异常一律按“没建议”处理，绝不打断仿真
                    data = None
            else:
                self.team.blackboard.publish(
                    sender=self.role, recipient="team", performative="inform",
                    topic="budget", subject=kind,
                    payload={"reason": "调用预算用尽，回退规则路径"},
                    t=self.team._now(),
                )
            with self._lock:
                self._inflight.pop(kind, None)
                if data is not None:
                    self._results[kind] = {"key": key, "data": data, "t": time.time()}
                else:
                    self.stats["llm_failed"] += 1
            self.team._end_job(self.role, kind, data is not None)

    # ------------------------------------------------------------------ 队列

    def submit(self, kind: str, key: str, messages: List[dict],
               cooldown: float, max_tokens: int) -> bool:
        now = time.time()
        with self._lock:
            if kind in self._inflight:
                return False
            if now - self._seen.get(kind, 0.0) < cooldown:
                return False
            self._seen[kind] = now
            self._inflight[kind] = key
        self.team._begin_job(self.role, kind)
        try:
            self.q.put_nowait({"kind": kind, "key": key, "messages": messages,
                               "max_tokens": max_tokens})
            self.stats["proposed"] += 1
            return True
        except queue.Full:
            with self._lock:
                self._inflight.pop(kind, None)
            self.team._end_job(self.role, kind, False)
            return False

    def take(self, kind: str, key: str) -> Optional[dict]:
        with self._lock:
            got = self._results.pop(kind, None)
        if got is None:
            return None
        if got["key"] != key:
            self.stats["dropped_stale"] += 1
            return None
        # 终止条件 #1：结果 TTL —— 键没变但时间太久，也不再用
        if time.time() - got["t"] > self.team.result_ttl:
            self.stats["dropped_expired"] += 1
            return None
        return got["data"]

    def stop(self) -> None:
        self._stop.set()

    def info(self) -> dict:
        with self._lock:
            return {
                "role": self.role,
                "stats": dict(self.stats),
                "inflight": sorted(self._inflight),
                "pending": self.q.qsize(),
            }


class Team:
    """多 Agent 决策内核：接口与 Advisor 兼容，可直接替换。"""

    def __init__(self, agent, llm, collaborate: bool = True,
                 max_calls: int = 150, max_rounds: int = 2,
                 result_ttl: float = 6.0, arbiter_mode: str = "rule"):
        self.agent = agent
        self.llm = llm
        self.collaborate = collaborate        # False 用于消融实验：有角色分工，无冲突协作
        # 仲裁模式：
        #   "rule" —— 纯规则修正（0 模型调用，旧行为，便于单测与降级）
        #   "llm"  —— 模型仲裁（看真实调度建议+诊断结论+冲突点+规则出裁决），
        #             输出再过规则闸门；无冲突时不调仲裁，冲突才多一次模型调用
        self.arbiter_mode = arbiter_mode if arbiter_mode in ("rule", "llm") else "rule"
        self.max_calls = max_calls
        self.max_rounds = max_rounds
        self.result_ttl = result_ttl
        self.allowed = {s.upper() for s in SKUS}
        self.blackboard = Blackboard()
        self.workers = {role: RoleWorker(self, role) for role in ROLES}
        self._lock = threading.Lock()
        self._inflight: Set[Tuple[str, str]] = set()
        self._call_count = 0
        self._idle = threading.Event()
        self._idle.set()
        self.stats = {
            "parse_ok": 0, "parse_rejected": 0,
            "rank_used": 0, "fault_used": 0,
            "invalid": 0, "conflicts": 0, "conflicts_resolved": 0,
            "fallback_rounds": 0, "budget_halts": 0,
            "rank_proposed": 0, "fault_proposed": 0,
            "arbiter_calls": 0, "arbiter_used": 0,
            "arbiter_fallbacks": 0, "arbiter_rule_fixes": 0,
        }
        self.started = time.time()

    # ------------------------------------------------------------------ 公共设施

    def _now(self) -> float:
        try:
            return float(self.agent.orch.w.time)
        except Exception:
            return 0.0

    def _budget_take(self) -> bool:
        """终止条件 #3：模型调用预算。用尽后所有角色静默回退规则，不再付费。"""
        with self._lock:
            if self.stats["budget_halts"] or self._call_count >= self.max_calls:
                self.stats["budget_halts"] = 1
                return False
            self._call_count += 1
            return True

    def _calls(self) -> int:
        return self._call_count

    def _begin_job(self, role: str, kind: str) -> None:
        with self._lock:
            self._inflight.add((role, kind))
            self._idle.clear()

    def _end_job(self, role: str, kind: str, ok: bool) -> None:
        with self._lock:
            self._inflight.discard((role, kind))
            if not self._inflight:
                self._idle.set()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """实验屏障：全部角色都没有在途请求。生产仿真不调用。"""
        return self._idle.wait(timeout)

    def stop(self) -> None:
        for worker in self.workers.values():
            worker.stop()

    def on_close(self, order_id: str) -> None:
        self.blackboard.release(order_id)

    # ------------------------------------------------------------------ 角色上下文

    @staticmethod
    def _role_messages(role: str, messages: List[dict]) -> List[dict]:
        """把角色卡拼到 system 提示最前面；不改原列表（可能被缓存/复用）。"""
        out = [dict(m) for m in messages]
        if out and out[0].get("role") == "system":
            out[0]["content"] = ROLE_CARDS[role] + "\n\n" + out[0]["content"]
        return out

    # ------------------------------------------------------------------ D1 接单

    def parse(self, view: dict) -> Optional[dict]:
        """同步：用户在等。由 intake 角色完成，校验不通过就退回规则解析。"""
        if not self._budget_take():
            return None
        messages = self._role_messages("intake", prompts.parse_messages(view))
        try:
            data = self.llm.json_chat(messages, max_tokens=320, tag="team:intake:parse")
        except Exception:
            data = None
        req = self._validate_parse(data)
        if req is None:
            self.stats["parse_rejected"] += 1
            return None
        priority = str(data.get("priority") or "normal").lower()
        if priority not in PARSE_PRIORITY:
            priority = "normal"
        note = str(data.get("note") or "")[:80]
        self.stats["parse_ok"] += 1
        self.blackboard.publish(
            sender="intake", recipient="team", performative="propose",
            topic="d1.parse", subject=",".join(sorted(req)),
            payload={"req": req, "priority": priority, "note": note},
            t=self._now(),
        )
        return {
            "req": req, "priority": priority, "note": note,
            "source": "多 Agent·接单",
        }

    def _validate_parse(self, data: Optional[dict]) -> Optional[Dict[str, int]]:
        """与 Advisor 同一套白名单/上限，避免两个入口校验口径漂移。"""
        if not isinstance(data, dict):
            return None
        items = data.get("items")
        if not isinstance(items, list):
            return None
        out: Dict[str, int] = {}
        for it in items:
            if not isinstance(it, dict):
                continue
            sku = str(it.get("sku", "")).upper().replace("SKU-", "").replace("SKU", "").strip()
            if sku not in self.allowed:
                continue
            try:
                qty = int(it.get("qty"))
            except (TypeError, ValueError):
                continue
            if qty <= 0:
                continue
            out[sku] = out.get(sku, 0) + min(qty, 30)
        if not out:
            return None
        if sum(out.values()) > 30:
            scale = 30 / sum(out.values())
            out = {k: max(1, int(v * scale)) for k, v in out.items()}
        return out

    # ------------------------------------------------------------------ D2 调度

    @staticmethod
    def _rank_key(view: dict) -> str:
        order_ids = sorted(o["id"] for o in view["orders"])
        return hashlib.sha1(json.dumps(order_ids, ensure_ascii=False).encode()).hexdigest()[:16]

    def _dispatcher_view(self, view: dict) -> dict:
        """调度视图 = 原派工视图 + 黑板上的受保护订单（协作信息，不是原始世界）。"""
        out = dict(view)
        now = self._now()
        protected = self.blackboard.protected_snapshot(now)
        if protected:
            out["protected_orders"] = {
                oid: {"action": p["action"], "cause": p["cause"]} for oid, p in protected.items()
            }
            out["collaboration_note"] = "protected_orders 中的订单由诊断 Agent 判定为可救，不要延后或降权。"
        return out

    def suggest_rank(self, view: dict, cooldown: float = 2.0) -> bool:
        msgs = self._role_messages("dispatcher", prompts.rank_messages(self._dispatcher_view(view)))
        ok = self.workers["dispatcher"].submit("rank", self._rank_key(view), msgs, cooldown, 300)
        if ok:
            self.stats["rank_proposed"] += 1
        return ok

    def take_rank(self, view: dict) -> Optional[dict]:
        data = self.workers["dispatcher"].take("rank", self._rank_key(view))
        if data is None:
            return None
        order_ids = {o["id"] for o in view["orders"]}
        task_ids = {c["task"] for c in view["candidates"]}
        task_order = {c["task"]: c["order"] for c in view["candidates"]}

        weights: Dict[str, float] = {}
        raw = data.get("weights")
        if isinstance(raw, dict):
            for k, v in raw.items():
                if k not in order_ids:
                    self.stats["invalid"] += 1
                    continue
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    self.stats["invalid"] += 1
                    continue
                weights[k] = min(2.0, max(0.5, f))
        defer: List[str] = []
        raw_defer = data.get("defer")
        if isinstance(raw_defer, list):
            for t in raw_defer:
                if isinstance(t, str) and t in task_ids and t not in defer:
                    defer.append(t)
        if not weights and not defer:
            self.stats["invalid"] += 1
            return None

        advice = {
            "weights": weights,
            "defer": defer[:2],
            "reason": str(data.get("reason") or "")[:60],
        }
        now = self._now()
        self.stats["rank_used"] += 1
        self.blackboard.publish(
            sender="dispatcher", recipient="arbiter", performative="propose",
            topic="d2.dispatch", subject=",".join(sorted(order_ids)),
            payload={"weights": dict(weights), "defer": list(advice["defer"]),
                     "reason": advice["reason"]},
            t=now,
        )
        conflicts = self._arbitrate_rank(advice, view, task_order, now)
        if conflicts:
            advice["conflicts"] = conflicts
        self.blackboard.remember_rank(advice, task_order)
        return advice

    @staticmethod
    def _detect_rank_conflicts(advice: dict, view: dict,
                               task_order: Dict[str, str],
                               protected: Set[str]) -> List[dict]:
        """只检查、不修改：诊断保护名单与调度建议哪里冲突。"""
        conflicts: List[dict] = []
        for tid in list(advice["defer"]):
            oid = task_order.get(tid)
            if oid in protected:
                conflicts.append({"type": "defer_blocked", "order": oid, "task": tid,
                                  "rule": "可救订单不得被延后"})
        for oid in protected:
            if oid in {o["id"] for o in view["orders"]}:
                w = advice["weights"].get(oid, 1.0)
                if w < 1.0:
                    conflicts.append({"type": "weight_restored", "order": oid,
                                      "from": w, "to": 1.0,
                                      "rule": "可救订单权重不得低于 1.0"})
        return conflicts

    @staticmethod
    def _apply_rank_rules(advice: dict, view: dict, task_order: Dict[str, str],
                          protected: Set[str]) -> List[dict]:
        """硬规则修正：可救订单不进 defer、权重不低于 1.0。

        既用于 arbiter_mode="rule"，也作为模型仲裁输出的最后一道规则闸门。
        """
        fixes: List[dict] = []
        for tid in list(advice["defer"]):
            oid = task_order.get(tid)
            if oid in protected:
                advice["defer"].remove(tid)
                fixes.append({"type": "defer_blocked", "order": oid, "task": tid,
                              "rule": "可救订单不得被延后"})
        for oid in protected:
            if oid in {o["id"] for o in view["orders"]}:
                w = advice["weights"].get(oid, 1.0)
                if w < 1.0:
                    advice["weights"][oid] = 1.0
                    fixes.append({"type": "weight_restored", "order": oid,
                                  "from": w, "to": 1.0,
                                  "rule": "可救订单权重不得低于 1.0"})
        return fixes

    def _llm_arbitrate_rank(self, advice: dict, view: dict, task_order: Dict[str, str],
                            protected_ids: Set[str], protected_snap: Dict[str, dict],
                            conflicts: List[dict], now: float) -> None:
        """模型仲裁：输入真实调度建议 + 诊断结论 + 冲突点 + 规则，输出最终裁决；
        裁决结果再由 `_apply_rank_rules` 过一遍规则闸门（模型违规/失败都兜得住）。"""
        order_ids = {o["id"] for o in view["orders"]}
        task_ids = set(task_order)
        subject = ",".join(sorted({c["order"] for c in conflicts}))
        self.stats["arbiter_calls"] += 1
        self.stats["arbiter_used"] += 1

        data = None
        if self._budget_take():
            msgs = self._role_messages(
                "arbiter", prompts.arbiter_messages(view, advice, protected_snap, conflicts))
            try:
                data = self.llm.json_chat(msgs, max_tokens=320, tag="team:arbiter:conflict")
            except Exception:
                data = None
        ok = (isinstance(data, dict) and isinstance(data.get("weights"), dict)
              and isinstance(data.get("defer"), list)
              and bool(data.get("weights") or data.get("defer")))

        if not ok:
            # 模型没给出可用裁决（或预算用尽）→ 规则兜底，不放大风险
            self.stats["arbiter_fallbacks"] += 1
            fixes = self._apply_rank_rules(advice, view, task_order, protected_ids)
            self.stats["conflicts_resolved"] += len(conflicts)
            message = {
                "verdict": "rule_fallback", "applied": fixes,
                "rule": "安全 > 完整交付 > 吞吐",
            }
            advice["arbiter"] = {"mode": "rule_fallback", "verdict": "rule_fallback",
                                 "reason": "模型仲裁无效，规则兜底", "rule_fixes": fixes}
        else:
            new_weights: Dict[str, float] = {}
            for k, v in data["weights"].items():
                if k not in order_ids:
                    self.stats["invalid"] += 1
                    continue
                try:
                    new_weights[k] = min(2.0, max(0.5, float(v)))
                except (TypeError, ValueError):
                    self.stats["invalid"] += 1
            new_defer: List[str] = []
            for t in data["defer"]:
                if isinstance(t, str) and t in task_ids and t not in new_defer:
                    new_defer.append(t)
            # 模型没提到的订单/任务沿用调度原建议；它明确给出的才覆盖
            merged_w = dict(advice["weights"])
            merged_w.update(new_weights)
            cand = {"weights": merged_w, "defer": new_defer[:2]}
            fixes = self._apply_rank_rules(cand, view, task_order, protected_ids)
            advice["weights"] = cand["weights"]
            advice["defer"] = cand["defer"]
            if fixes:
                self.stats["arbiter_rule_fixes"] += len(fixes)
            verdict_text = str(data.get("verdict") or "override")[:20]
            reason = str(data.get("reason") or "")[:60]
            self.stats["conflicts_resolved"] += len(conflicts)
            advice["arbiter"] = {"mode": "llm", "verdict": verdict_text,
                                 "reason": reason, "rule_fixes": fixes}
            message = {
                "verdict": verdict_text, "applied": conflicts, "rule_fixes": fixes,
                "reason": reason, "rule": "安全 > 完整交付 > 吞吐", "arbiter": "llm",
            }
        self.blackboard.publish(
            sender="arbiter", recipient="dispatcher", performative="verdict",
            topic="conflict", subject=subject, payload=message,
            t=now, round_=self._arb_rounds,
        )

    def _arbitrate_rank(self, advice: dict, view: dict,
                        task_order: Dict[str, str], now: float) -> List[dict]:
        """调度提议 vs 诊断保护名单：冲突裁决。

        规则（安全 > 完整交付 > 吞吐）：
          · 受保护订单的任务不得出现在 defer；
          · 受保护订单的权重不得低于 1.0。
        arbiter_mode="llm" 时先由仲裁 Agent 结合双方真实结论 + 规则做裁决，再过规则闸门；
        arbiter_mode="rule" 时直接按规则修正。collaborate=False 只记录不干预（消融臂）。
        """
        protected = self.blackboard.protected_ids(now) if self.collaborate else set()
        if not protected:
            return []
        conflicts = self._detect_rank_conflicts(advice, view, task_order, protected)
        if not conflicts:
            return []
        self.stats["conflicts"] += len(conflicts)
        # 终止条件 #2：轮次上限。超过就回退到保守建议（不延后、权重中性）。
        self._arb_rounds = getattr(self, "_arb_rounds", 0) + 1
        if self._arb_rounds > self.max_rounds:
            self.stats["fallback_rounds"] += 1
            advice["defer"] = []
            advice["weights"] = {oid: 1.0 for oid in {o["id"] for o in view["orders"]}}
            self.blackboard.publish(
                sender="arbiter", recipient="team", performative="verdict",
                topic="conflict", subject=",".join(sorted(protected)),
                payload={"verdict": "fallback", "round": self._arb_rounds,
                         "reason": "冲突轮次超限，回退保守规则"},
                t=now, round_=self._arb_rounds,
            )
            return conflicts
        subject = ",".join(sorted({c["order"] for c in conflicts}))
        self.blackboard.publish(
            sender="diagnostician", recipient="dispatcher", performative="challenge",
            topic="conflict", subject=subject,
            payload={"objection": "该单已被诊断为可救，不接受延后/降权",
                     "evidence": [c["rule"] for c in conflicts]},
            t=now, round_=self._arb_rounds,
        )
        if self.arbiter_mode == "llm":
            snap = self.blackboard.protected_snapshot(now)
            self._llm_arbitrate_rank(advice, view, task_order, protected,
                                     snap, conflicts, now)
        else:
            fixes = self._apply_rank_rules(advice, view, task_order, protected)
            self.stats["conflicts_resolved"] += len(conflicts)
            self.blackboard.publish(
                sender="arbiter", recipient="dispatcher", performative="verdict",
                topic="conflict", subject=subject,
                payload={"verdict": "override", "applied": fixes,
                         "rule": "完整交付 > 吞吐"},
                t=now, round_=self._arb_rounds,
            )
        return conflicts

    # ------------------------------------------------------------------ D3 诊断

    @staticmethod
    def _fault_key(view: dict, order_id: str) -> str:
        blob = json.dumps([order_id, view["order"]["shipped"], view["station"]],
                          ensure_ascii=False, sort_keys=True)
        return hashlib.sha1(blob.encode()).hexdigest()[:16]

    def suggest_fault(self, view: dict, episodic: List[dict], order_id: str,
                      cooldown: float = 1.0) -> bool:
        msgs = self._role_messages("diagnostician", prompts.fault_messages(view, episodic))
        ok = self.workers["diagnostician"].submit(
            "fault", self._fault_key(view, order_id), msgs, cooldown, 320)
        if ok:
            self.stats["fault_proposed"] += 1
            self.blackboard.publish(
                sender="orchestrator", recipient="diagnostician", performative="inform",
                topic="d3.diagnose", subject=order_id,
                payload={"reason": "订单停滞，请求归因", "idle_s": view["order"].get("idle_since_s")},
                t=self._now(),
            )
        return ok

    def take_fault(self, view: dict, order_id: str) -> Optional[dict]:
        data = self.workers["diagnostician"].take("fault", self._fault_key(view, order_id))
        if data is None:
            return None
        cause = str(data.get("cause") or "").strip()
        action = str(data.get("action") or "").strip()
        if cause not in FAULT_CAUSE or action not in FAULT_ACTION:
            self.stats["invalid"] += 1
            return None
        try:
            conf = float(data.get("confidence") or 0.5)
        except (TypeError, ValueError):
            conf = 0.5
        verdict = {
            "cause": cause,
            "action": action,
            "confidence": min(1.0, max(0.0, conf)),
            "reason": str(data.get("reason") or "")[:60],
        }
        now = self._now()
        self.stats["fault_used"] += 1
        self.blackboard.publish(
            sender="diagnostician", recipient="arbiter", performative="propose",
            topic="d3.diagnose", subject=order_id,
            payload={"cause": cause, "action": action, "confidence": verdict["confidence"],
                     "reason": verdict["reason"]},
            confidence=verdict["confidence"], t=now,
        )
        conflicts = self._arbitrate_fault(verdict, order_id, now)
        if conflicts:
            verdict["conflicts"] = conflicts
        return verdict

    def _arbitrate_fault(self, verdict: dict, order_id: str, now: float) -> List[dict]:
        """诊断结论与上一轮派工建议的冲突检查 + 保护名单更新。

        · retry/replan（可救）→ 进入保护名单（默认 25 仿真秒），
          若上一轮调度正延后/压低这单，发 challenge 给 dispatcher；
        · degrade/abort（放弃完整交付）→ 解除保护，并发 inform 说明承诺变化；
        · 其余（如 retry 但整体是无解）不动。
        """
        action = verdict["action"]
        conflicts: List[dict] = []
        if action in ("retry", "replan"):
            if self.collaborate:
                self.blackboard.protect(order_id, action, verdict["cause"], now + 25.0,
                                        confidence=verdict.get("confidence"),
                                        reason=verdict.get("reason", ""))
            last = self.blackboard.last_rank()
            if last and self.collaborate:
                deferred = any(last["task_order"].get(t) == order_id for t in last["defer"])
                low = last["weights"].get(order_id, 1.0) < 1.0
                if deferred or low:
                    conflicts.append({
                        "type": "dispatch_pressure" if low else "dispatch_defer",
                        "order": order_id, "rule": "调度曾延后/降权，诊断判定可救",
                    })
                    self.stats["conflicts"] += len(conflicts)
                    self.blackboard.publish(
                        sender="diagnostician", recipient="dispatcher",
                        performative="challenge", topic="conflict", subject=order_id,
                        payload={"objection": "上一轮派工延后/压低了可救订单，请恢复",
                                 "evidence": {"defer": last["defer"],
                                              "weights": last["weights"]}},
                        t=now,
                    )
                    self.stats["conflicts_resolved"] += len(conflicts)
        elif action in ("degrade", "abort"):
            self.blackboard.release(order_id)
            if self.collaborate:
                self.blackboard.publish(
                    sender="diagnostician", recipient="intake",
                    performative="inform", topic="d3.diagnose", subject=order_id,
                    payload={"commitment_change": "完整交付 → 部分交付/中止",
                             "action": action, "reason": verdict["reason"]},
                    t=now,
                )
        return conflicts

    # ------------------------------------------------------------------ 信息

    def info(self) -> dict:
        return {
            "mode": "multi",
            "collaborate": self.collaborate,
            "arbiter_mode": self.arbiter_mode,
            "roles": list(ROLES),
            "stats": dict(self.stats),
            "budget": {"max_calls": self.max_calls, "calls": self._calls(),
                       "max_rounds": self.max_rounds, "result_ttl_s": self.result_ttl},
            "workers": {role: w.info() for role, w in self.workers.items()},
            "messages": self.blackboard.history(limit=12),
            "protected": list(self.blackboard.protected_ids(self._now())),
            "inflight": sorted(f"{r}:{k}" for r, k in self._inflight),
            "elapsed_s": round(time.time() - self.started, 2),
        }

"""决策顾问：把「问模型」这件事和「跑仿真」解耦。

为什么必须异步：
  模型一次往返 1–3 秒，而仿真是 60 帧/秒。若在 tick 里同步等模型，
  整个世界会卡住、车停在半路、画面冻住 —— 这在答辩现场是致命的。
  真实系统也是这么做的：**决策走异步通道，执行永远用当前可得的最优解**。

所以这里的约定是：
  · 提交是「非阻塞」的：ask_* 只往队列里放一条，立刻返回
  · 结果是「带键的」：只有键（订单集合 / 候选任务集合）没变才被采纳，
    世界变了就丢弃 —— 防止用过期建议指挥当前状态
  · 一切输出都要过**校验**：模型说 A 就是 A，越界的字段直接丢掉，
    不合法就退回规则路径，绝不让非法指令进执行层

── 三类决策与「检索/取回」规则（定位索引，按函数名找）────────────────────
  D1 parse()          同步，语义解析：一句话 → {SKU: 件数}
      _validate_parse()  【校验】SKU 白名单 + 件数裁剪（单值 ≤30、总量 ≤30 等比缩放）
  D2 suggest_rank() / take_rank()     异步，派工权重（谁急谁缓）
      _rank_key()        【键】只取「订单集合」做 SHA-1 —— 键粗、建议才活得久
      take_rank()        【校验】订单 id 白名单、权重夹到 0.5–2.0、defer 只认当前候选任务
  D3 suggest_fault() / take_fault()   异步，异常归因（缺料/饿死/卡死/账目不符）
      _fault_key()       【键】订单 + 已出库量 + 工位静态量 —— 刻意排除车队状态
      take_fault()       【校验】cause/action 必须落在枚举集合内，confidence 夹到 0–1
  公共 _take()         【过期作废】键不符即丢弃，并计 dropped_stale
       _submit()        【节流】同类请求在途时不再提交；有 cooldown 冷却

  ★ 注意分工：这里只做「建议的有效性检索」（键 + 校验）；
    真正的「历史相似度检索」在 memory.similar_failures()（Jaccard ≥0.5），
    由 agent.diagnose() 取来塞进 D3 提示词，两者配合才构成“相似案例参考”。
"""

from __future__ import annotations

import hashlib
import json
import queue
import threading
import time
from typing import Dict, List, Optional

from . import prompts
from .llm import LLMClient, LLMError

PARSE_PRIORITY = {"low", "normal", "urgent"}
FAULT_CAUSE = {"stock_shortage", "device_starvation", "device_stuck", "data_mismatch"}
FAULT_ACTION = {"retry", "degrade", "replan", "abort"}


class Advisor:
    """三类决策：parse（同步）/ rank（异步）/ fault（异步）。"""

    def __init__(self, llm: LLMClient, allowed_skus: List[str]):
        self.llm = llm
        self.allowed = {s.upper() for s in allowed_skus}
        self._q: "queue.Queue[dict]" = queue.Queue(maxsize=32)
        self._results: Dict[str, dict] = {}
        self._inflight: Dict[str, str] = {}
        self._seen: Dict[str, float] = {}
        self._lock = threading.Lock()
        self._stop = threading.Event()
        self._idle = threading.Event()
        self._idle.set()
        self.stats = {
            "rank_proposed": 0, "rank_used": 0, "fault_proposed": 0, "fault_used": 0,
            "parse_ok": 0, "parse_rejected": 0, "invalid": 0, "dropped_stale": 0,
        }
        self._worker = threading.Thread(target=self._loop, name="llm-advisor", daemon=True)
        self._worker.start()

    def stop(self) -> None:
        self._stop.set()

    def wait_idle(self, timeout: float = 30.0) -> bool:
        """实验的显式决策屏障；生产仿真不调用，不改变原有异步执行。"""
        return self._idle.wait(timeout)

    # ------------------------------------------------------------------ 队列

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                job = self._q.get(timeout=0.2)
            except queue.Empty:
                continue
            kind, key, messages = job["kind"], job["key"], job["messages"]
            try:
                data = self.llm.json_chat(messages, max_tokens=job.get("max_tokens", 480), tag=kind)
            except LLMError:
                data = None
            with self._lock:
                self._inflight.pop(kind, None)
                if data is not None:
                    self._results[kind] = {"key": key, "data": data, "t": time.time()}
                if not self._inflight:
                    self._idle.set()

    def _submit(self, kind: str, key: str, messages: List[dict], cooldown: float) -> bool:
        """【节流】提交一次异步请求，返回是否真的入队。

        三重闸门，防止模型被「每帧一条」打爆：
          · inflight：同类请求还在跑就不重复提；
          · cooldown：同类请求距上次提交不足冷却时间就跳过；
          · maxsize=32：队列满了直接放弃（丢弃一次建议比阻塞仿真安全）。
        """
        now = time.time()
        with self._lock:
            if kind in self._inflight:
                return False
            if now - self._seen.get(kind, 0.0) < cooldown:
                return False
            self._seen[kind] = now
            self._inflight[kind] = key
            self._idle.clear()
        try:
            self._q.put_nowait({"kind": kind, "key": key, "messages": messages})
            return True
        except queue.Full:
            with self._lock:
                self._inflight.pop(kind, None)
                if not self._inflight:
                    self._idle.set()
            return False

    def _take(self, kind: str, key: str) -> Optional[dict]:
        """【取回 / 过期作废】把结果取出来，但先验键：键不符即丢弃。

        这是整套异步决策的正确性核心：
          模型算建议用的是「提交那一刻的世界」，取回时世界已经往前走了；
          键不符 = 世界结构变了 → 旧建议作废，宁可这次不用，也不能拿它指挥当前状态。
        丢弃会计入 stats["dropped_stale"]，这个数长期偏高说明键设计得太细。
        """
        with self._lock:
            got = self._results.pop(kind, None)
        if got is None:
            return None
        if got["key"] != key:
            self.stats["dropped_stale"] += 1
            return None
        return got["data"]

    # ------------------------------------------------------------------ D1 解析

    def parse(self, view: dict):
        """同步调用：用户在等，慢一点可以接受，但必须给结果。"""
        try:
            data = self.llm.json_chat(prompts.parse_messages(view), max_tokens=320, tag="parse")
        except LLMError:
            return None
        req = self._validate_parse(data)
        if req is None:
            self.stats["parse_rejected"] += 1
            return None
        self.stats["parse_ok"] += 1
        return {
            "req": req,
            "priority": (data.get("priority") or "normal").lower()
            if str(data.get("priority", "")).lower() in PARSE_PRIORITY
            else "normal",
            "note": str(data.get("note") or "")[:80],
        }

    def _validate_parse(self, data: Optional[dict]) -> Optional[Dict[str, int]]:
        """【D1 校验规则】把模型输出裁成「只可能是真货」的需求向量。

        四道过滤，任何一条不通过就丢该项（不是整单失败）：
          ① SKU 必须在白名单（allowed = 仿真里真实存在的 A–E）；
          ② qty 能被 int() 解析且 >0；
          ③ 单 SKU 上限 30（防止模型写「999 件」把计划撑爆）；
          ④ 总量上限 30，超了按同比例缩放（保形状、压规模）。
        返回空 dict 已在上游转成 None → 调用方退回规则解析。
        """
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

    # ------------------------------------------------------------------ D2 派工

    @staticmethod
    def _rank_key(view: dict) -> str:
        """【D2 键】建议的有效性只绑在「这批订单」上。

        权重本身是订单级的，任务会随着派车不断减少 —— 若把任务 id 也算进键，
        1 秒后就必然失效，建议永远用不上。所以键取粗粒度，具体任务是否还
        存在，留给校验阶段按当前候选集逐条核对。

        实测对比：细键（订单+任务+空闲车）→ rank_used=0、dropped_stale=4；
                  粗键（仅订单集合）    → rank_used=5/5。
        结论：异步建议的键要「跟决策的作用域一样粗」，不是「跟快照一样细」。
        """
        order_ids = sorted(o["id"] for o in view["orders"])
        return hashlib.sha1(json.dumps(order_ids, ensure_ascii=False).encode()).hexdigest()[:16]

    def suggest_rank(self, view: dict, cooldown: float = 2.0) -> bool:
        ok = self._submit("rank", self._rank_key(view), prompts.rank_messages(view), cooldown)
        if ok:
            self.stats["rank_proposed"] += 1
        return ok

    def take_rank(self, view: dict) -> Optional[dict]:
        """【D2 取回 + 校验】把权重与延后名单裁成「只能影响本次候选」的形态。

        校验三件事（模型越界不影响正确性，只损失这次建议）：
          · weights 的键必须是当前在执订单，非本单的一律丢弃；
          · 权重夹到 [0.5, 2.0]：模型给 10 倍权重会把公平保底冲垮；
          · defer 只能点名当前候选任务，最多 2 条（多了等于把调度权交给模型）。
        """
        order_ids = {o["id"] for o in view["orders"]}
        task_ids = {c["task"] for c in view["candidates"]}
        data = self._take("rank", self._rank_key(view))
        if data is None:
            return None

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
        defer = []
        raw_defer = data.get("defer")
        if isinstance(raw_defer, list):
            for t in raw_defer:
                if isinstance(t, str) and t in task_ids and t not in defer:
                    defer.append(t)
        if not weights and not defer:
            self.stats["invalid"] += 1
            return None
        self.stats["rank_used"] += 1
        return {
            "weights": weights,
            "defer": defer[:2],
            "reason": str(data.get("reason") or "")[:60],
        }

    # ------------------------------------------------------------------ D3 归因

    @staticmethod
    def _fault_key(view: dict, order_id: str) -> str:
        """【D3 键】归因的有效性绑在「订单 + 当前静态处境」上。

        刻意不把车队状态放进去：车本来就在动，一算进去建议必然过期；
        而真正决定归因结论的是「工位有多少货、箱里有多少、还差多少」。

        键 = (订单号, 已出库量, 工位状态)：只要工位构成没变，
        上次的归因结论就仍然成立 —— 这正是「托底 #3 诊断宽限」依赖的缓存。
        """
        blob = json.dumps(
            [order_id, view["order"]["shipped"], view["station"]],
            ensure_ascii=False,
            sort_keys=True,
        )
        return hashlib.sha1(blob.encode()).hexdigest()[:16]

    def suggest_fault(self, view: dict, episodic: List[dict], order_id: str, cooldown: float = 1.0) -> bool:
        key = self._fault_key(view, order_id)
        ok = self._submit("fault", key, prompts.fault_messages(view, episodic), cooldown)
        if ok:
            self.stats["fault_proposed"] += 1
        return ok

    def take_fault(self, view: dict, order_id: str) -> Optional[dict]:
        """【D3 取回 + 校验】归因必须落在枚举内，才算「可用建议」。

        为什么用枚举而不是自由文本：归因结果直接驱动托底动作（retry/replan/degrade/abort），
        写错一个词就等于下错一道指令。所以：
          · cause ∈ {缺料, 设备饿死, 设备卡死, 账目不符}，action ∈ 四档，否则整条丢弃；
          · confidence 夹到 [0, 1]，交给 agent.diagnose() 判断「够不够格直接中止」。
        """
        data = self._take("fault", self._fault_key(view, order_id))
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
        self.stats["fault_used"] += 1
        return {
            "cause": cause,
            "action": action,
            "confidence": min(1.0, max(0.0, conf)),
            "reason": str(data.get("reason") or "")[:60],
        }

    # ------------------------------------------------------------------ 信息

    def info(self) -> dict:
        return {
            "stats": dict(self.stats),
            "pending": self._q.qsize(),
            "inflight": sorted(self._inflight.keys()),
        }

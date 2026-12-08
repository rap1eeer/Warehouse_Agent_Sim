"""五级记忆（M0–M4）：每一级都有自己的**数据结构**、**写入时机**和**失效策略**。

    级别  名称      存什么                          失效策略
    ──────────────────────────────────────────────────────────────────────
    M0   瞬时观测   最近两帧世界快照 + 帧间差分      帧覆盖：deque(maxlen=2)，新帧挤掉旧帧
    M1   工作记忆   当前每个订单的上下文与承诺量     订单边界：订单结束/中止即整条删除
    M2   情景记忆   历史订单结局（成败 + 原因）      容量淘汰：FIFO 保留最近 24 条
    M3   语义记忆   货架库存、工位布局等世界事实     版本失效：库存指纹变化即整表重建
    M4   程序记忆   单趟耗时 / 订单周期 / SKU 吞吐   滑窗 + 漂移检测：偏离窗口均值 30% 触发重估

这套分级的用处不是「存得多」，而是**每级都能回答一个不同的问题**：
  M0 刚才发生了什么变化？   M1 这单现在缺什么？   M2 上次同类问题怎么错的？
  M3 哪里还有货？           M4 一般要多久？

── 定位索引（按函数名找；行号会随注释变化，不要按行号硬编码）──────────────
  M0  observe()          每帧写入一帧（deque maxlen=2，只留两帧用于差分）
      delta()            帧间差分：车相位 / 箱内 / 出库量，变了什么
      stalled_frames()   连续无变化帧数，作为「是不是死了」的信号
  M1  bind()             建单时写入（工位、需求、计划趟数）
      touch()            每帧同步已出库量（派生视图，不复制任务表）
      note_repair()      每次模型处置后追加一条（动作、原因、时刻），并计模型调用数
      working()/drop()   读取 / 订单边界失效
  M2  record_episode()   订单终态写入（需求、实出、原因、归因、耗时、趟数）
      similar_failures() 【检索规则】Jaccard 重合度 ≥0.5 取最相似 3 条，喂给 D3 归因
  M3  facts()            库存指纹（SHA-1 前 12 位）版本校验 + 整表重建
  M4  observe_trip()     单趟耗时写入（40 趟滑窗）+ 30% 漂移检测
      observe_cycle()    订单周期写入（20 单滑窗）
      estimate_trip()/estimate_cycle()/eta()  读取：均值估计 + 冷启动兜底
  ── 汇总    summary()（面板/接口）、context_for_dispatch()（进提示词的统计量）

与代码的对应关系（谁在写、谁在读）：
  · 写：Orchestrator.tick() → agent.frame() → observe()；建单 → bind()；
        _delivered() → agent.on_trip() → observe_trip()；订单终态 → agent.close() → record_episode()/drop()
  · 读：agent.dispatch_advice() 读 context_for_dispatch() + facts()；
        agent.diagnose()/observe() 读 similar_failures()；面板读 summary()
"""

from __future__ import annotations

import hashlib
import math
from collections import deque
from typing import Deque, Dict, List, Optional

from sim.world import World


class Frame:
    """M0 的一帧：只保留决策相关量，不存整个 world。

    为什么是「拷贝出来的一小撮数」而不是 world 引用：
      · world 每帧都在变，存引用等于存了个「会自己更新」的假历史，帧差永远为 0；
      · 只挑决策用得到的量（料箱、订单箱、车相位、订单进度），内存是常数级。

    __slots__ 是刻意的：一帧里只有这 5 个字段，避免每帧给几万个对象挂 __dict__。
    """

    __slots__ = ("t", "totes", "bins", "shuttle_phase", "order_progress")

    def __init__(self, t: float, totes, bins, shuttle_phase, order_progress):
        self.t = t
        self.totes = totes                      # {工位: {SKU: 件数}} 工位缓存（料箱）
        self.bins = bins                        # {工位: {SKU: 件数}} 订单箱内已拣
        self.shuttle_phase = shuttle_phase      # {车: 相位} 空闲/去货架/装货/回站…
        self.order_progress = order_progress    # {订单: {SKU: 已出库}}

    def as_dict(self) -> dict:
        return {
            "t": round(self.t, 2),
            "totes": self.totes,
            "bins": self.bins,
            "shuttle_phase": self.shuttle_phase,
            "order_progress": self.order_progress,
        }


class MemoryStack:
    """五级记忆的容器。所有层共用一个实例，随 Agent 生命周期存活。"""

    def __init__(self, episodic_cap: int = 24, drift_threshold: float = 0.30):
        # ===== M0 瞬时观测 =================================================
        # 写入：每帧一次（60 帧/秒）
        # 失效：帧覆盖 —— deque 满了自动丢最旧的一帧，永不累积、不需要 TTL
        # 容量 2 的理由：差分只需要「这一帧 vs 上一帧」；第 3 帧就是纯包袱
        self._frames: Deque[Frame] = deque(maxlen=2)
        # ===== M1 工作记忆 =================================================
        # 写入：建单 bind / 每帧 touch / 每次模型处置 note_repair
        # 失效：订单边界 —— 订单终态时 drop()，整条删除，不跨单复用
        # 为什么按订单分条：两单并行的承诺量必须隔离，否则 A 单的已派车量会污染 B 单
        self._working: Dict[str, dict] = {}
        # ===== M2 情景记忆 =================================================
        # 写入：订单终态时 record_episode()
        # 失效：容量淘汰 —— 只保留最近 24 条（FIFO），情景记忆不承担长期档案
        self.episodes: Deque[dict] = deque(maxlen=episodic_cap)
        # ===== M3 语义记忆 =================================================
        # 写入：facts() 首次调用或指纹变化时整表重建
        # 失效：版本失效 —— 版本号（指纹）与当前世界不符即重建，不是定时刷新
        self._facts: dict = {}
        self._facts_version: str = ""
        self.facts_rebuilds: int = 0     # 重建次数，面板可见（≈ 装车次数）
        # ===== M4 程序记忆 =================================================
        # 写入：每趟出库 / 每单完成
        # 失效：滑窗 + 漂移检测 —— 样本出窗即自然淘汰；偏离均值 30% 判为世界模型过时
        self._trips: Deque[float] = deque(maxlen=40)    # 最近 40 趟单趟耗时
        self._cycle: Deque[float] = deque(maxlen=20)    # 最近 20 单订单周期
        self._per_sku: Dict[str, int] = {}              # 各 SKU 累计吞吐（不清零）
        self.drift_threshold = drift_threshold
        self.drift_events: int = 0
        self._baseline_trip: Optional[float] = None     # 漂移发生时的旧均值，留作对照

    # ══════════════════════════════════════════════════════════════════════
    # M0 瞬时观测 —— 「刚才变了什么」
    #   数据结构：deque(maxlen=2)，元素是 Frame（纯数据，无引用）
    #   写入时机：Orchestrator.tick() 每帧 → agent.frame() → observe()
    #   失效策略：帧覆盖。没有 TTL、没有清理逻辑，deque 自己挤掉最旧帧。
    #   读取者：delta()/stalled_frames() 给日志与归因；异步建议的时效语义也以此为准
    # ══════════════════════════════════════════════════════════════════════

    def observe(self, world: World, orch) -> Frame:
        """【M0 写入】把当前世界裁剪成一帧。

        注意三个 dict 都是**新建**的（dict(st.totes) 等），不是 world 里的引用；
        order_progress 只取 shipped，不含任务表 —— 帧里不放大对象，才能每帧都做。
        """
        frame = Frame(
            t=world.time,
            totes={st.id: dict(st.totes) for st in world.stations},
            bins={st.id: dict(st.bin_items) for st in world.stations},
            shuttle_phase={s.id: s.phase for s in world.shuttles},
            order_progress={o["id"]: dict(o.get("shipped", {})) for o in orch.orders},
        )
        self._frames.append(frame)      # 超过 2 帧时，最旧的一帧在这里被静默丢弃
        return frame

    def delta(self) -> dict:
        """【M0 读取】帧间差分：这一帧相比上一帧，哪里变了。给日志/归因用。

        只比三类「决策相关」的变化：车相位、箱内构成、订单出库量。
        比位置更稳：位置每帧都在变，相位变了才代表状态推进。
        """
        if len(self._frames) < 2:
            return {}
        a, b = self._frames[0], self._frames[1]
        changed = {}
        for sid, ph in b.shuttle_phase.items():
            if a.shuttle_phase.get(sid) != ph:
                changed[f"车{sid}"] = f"{a.shuttle_phase.get(sid)}→{ph}"
        for sid in b.bins:
            if a.bins.get(sid) != b.bins.get(sid):
                changed[f"箱{sid}"] = f"{a.bins.get(sid)}→{b.bins.get(sid)}"
        for oid, prog in b.order_progress.items():
            if a.order_progress.get(oid) != prog:
                changed[f"单{oid}"] = "出库量变化"
        return changed

    def stalled_frames(self) -> int:
        """【M0 读取】连续多少帧完全没有变化 —— 用来判断「是不是死了」。

        只是信号，不是判决：真正的失效判定在 Orchestrator._stalled()（看还有没有货能来）。
        """
        if len(self._frames) < 2:
            return 0
        return 0 if self.delta() else 1

    # ══════════════════════════════════════════════════════════════════════
    # M1 工作记忆 —— 「这单现在缺什么」
    #   数据结构：dict[订单号] → 派生视图（工位/需求/已出库/趟数/修复记录）
    #   写入时机：bind() 建单、touch() 每帧、note_repair() 每次模型处置
    #   失效策略：订单边界。complete/failed/partial 任一终态 → drop() 整条删除
    #   读取者：决策层（派工/归因要判断缺口）、面板
    #   ★ 设计要点：任务表不复制进来。编排器的 order["tasks"] 是唯一事实源，
    #     M1 只存「可读的快照」，否则两处状态一旦不同步就无法判断谁对。
    # ══════════════════════════════════════════════════════════════════════

    def bind(self, order: dict) -> None:
        """【M1 写入】订单开工：为这单开一条工作记忆（此时工位已绑定）。"""
        self._working[order["id"]] = {
            "station": order["station"],        # 槽位归属：这单独占哪个工位
            "demand": dict(order["req"]),       # 需求向量（不随进度变化）
            "shipped": dict(order.get("shipped", {})),   # 已出库（每帧刷新）
            "trips_planned": len(order["tasks"]),        # 开工时计划几趟
            "llm_calls": 0,                     # 这单消耗了几次模型决策（成本可观测）
            "repairs": [],                      # 修复流水：动作 / 原因 / 时刻
            "born": order["started"],           # 建单时刻，用于算推进速度
        }

    def touch(self, order: dict) -> None:
        """【M1 每帧刷新】只同步「已出库量」——它是缺口计算的唯一变量。

        刻意不同步任务表：任务表由编排器改写（replan 会整体换掉），
        同步进来只会制造两份可能不一致的副本。
        """
        w = self._working.get(order["id"])
        if w is None:
            return
        w["shipped"] = dict(order.get("shipped", {}))

    def note_repair(self, order_id: str, action: str, reason: str, t: float) -> None:
        """【M1 写入】记录一次模型处置。既是审计日志，也是「修了几次」的计数来源。"""
        w = self._working.get(order_id)
        if w is None:
            return
        w["repairs"].append({"t": round(t, 2), "action": action, "reason": reason})
        w["llm_calls"] = w.get("llm_calls", 0) + 1

    def working(self, order_id: str) -> Optional[dict]:
        """【M1 读取】按订单号取工作记忆（不存在返回 None，调用方需容错）。"""
        return self._working.get(order_id)

    def drop(self, order_id: str) -> None:
        """【M1 失效】订单边界失效：单一且彻底，避免残留承诺量污染下一单。

        这是「订单串味」类 bug 的根治点：只要终态一定删，新单就永远看到干净的槽位。
        """
        self._working.pop(order_id, None)

    # ══════════════════════════════════════════════════════════════════════
    # M2 情景记忆 —— 「上次同类问题怎么错的」
    #   数据结构：deque(maxlen=24)，元素是一次订单结局
    #   写入时机：agent.close() → record_episode()（每个订单终态各一条）
    #   失效策略：容量淘汰 FIFO。情景记忆只服务归因，不做长期档案，故不设持久化
    #   读取者：D3 归因（similar_failures 检索）、复盘面板
    # ══════════════════════════════════════════════════════════════════════

    def record_episode(self, order: dict, cause: str = "", action: str = "") -> None:
        """【M2 写入】记下这单的结局。cause/action 由 D3 归因回填，供下次检索。"""
        self.episodes.append(
            {
                "id": order["id"],
                "demand": dict(order["req"]),        # 需求形状，检索时比对
                "shipped": dict(order.get("shipped", {})),
                "status": order.get("status"),       # done / failed / partial
                "reason": order.get("reason", ""),   # 人类可读的失败原因
                "cause": cause,                      # 归因类别（stock_shortage 等）
                "action": action,                    # 当时的处置（retry/degrade/replan/abort）
                "elapsed": round(order.get("elapsed", 0.0), 1),
                "trips": len(order["tasks"]),
            }
        )

    def similar_failures(self, demand: Dict[str, int], limit: int = 3) -> List[dict]:
        """【M2 检索规则】找形状相似的历史失败，喂给 D3 归因当参照。

        相似度定义（这里没有向量库，用的是可解释的集合重合度）：
            sim = |需求SKU ∩ 历史SKU| / |需求SKU ∪ 历史SKU|      （Jaccard）
        · 只比 SKU 集合，不比件数：3 件 A 和 5 件 A 是同一类问题，件数差异另行判断；
        · 阈值 0.5：低于一半重合就认为不是同类单，宁可让模型从零推理；
        · 排序取前 limit=3：提示词只放 3 条，多了反而稀释注意力；
        · 只从 status != done 的条目里找：成功单没有「怎么坏的」可借鉴。
        """
        def overlap(d):
            keys = set(d) | set(demand)
            return len(set(d) & set(demand)) / max(1, len(keys))

        scored = []
        for e in self.episodes:
            if e["status"] == "done":
                continue
            s = overlap(e["demand"])
            if s >= 0.5:
                scored.append((s, e))
        scored.sort(key=lambda x: -x[0])
        return [
            {
                "id": e["id"],
                "demand": e["demand"],
                "cause": e.get("cause") or e.get("reason") or "未归因",
                "action": e.get("action") or "",
            }
            for _, e in scored[:limit]
        ]

    # ══════════════════════════════════════════════════════════════════════
    # M3 语义记忆 —— 「哪里还有货」
    #   数据结构：一张事实表（货架库存 + 端口坐标 + 工位布局 + SKU 总量）+ 版本号
    #   写入时机：首次读取时构建；指纹变化时整表重建
    #   失效策略：**版本失效** —— 用库存指纹当版本号，与当前世界不符就重建，
    #             而不是「每 N 秒刷新」。因为库存是在动作瞬间变的，定时刷新必然滞后
    #   读取者：派工提示词（给模型库存全景）、规划期核对
    #   ★ 成本：一次装车就变指纹 → 重建次数 ≈ 装车次数；表很小（30 货架），可接受
    # ══════════════════════════════════════════════════════════════════════

    def facts(self, world: World) -> dict:
        """【M3 读取 + 版本校验】世界事实表。库存指纹变了就整表重建。

        指纹算法：把所有 (货架号, SKU, 数量) 按字典序排序后串起来做 SHA-1。
          · 排序是为了「顺序无关」：货架遍历顺序变了不会误判成新版本；
          · 取前 12 位足够：这是变更检测，不是安全签名。
        这就是「读缓存前先验版本」的落地：版本不同 → 旧副本整体作废，不做增量修补。
        """
        h = hashlib.sha1()
        for r in sorted(world.racks, key=lambda x: x.id):
            for k in sorted(r.stock):
                h.update(f"{r.id}{k}{r.stock[k]}".encode())
        ver = h.hexdigest()[:12]
        if ver != self._facts_version:
            self._facts_version = ver
            self.facts_rebuilds += 1
            self._facts = {
                "version": ver,
                "racks": {
                    r.id: {"stock": dict(r.stock), "port": [round(r.port[0], 1), round(r.port[1], 1)]}
                    for r in world.racks
                },
                "stations": {
                    st.id: {"bays": [list(b) for b in st.bays], "bin_pos": list(st.bin_pos)}
                    for st in world.stations
                },
                "sku_total": {
                    k: sum(r.stock.get(k, 0) for r in world.racks)
                    for k in {k for r in world.racks for k in r.stock}
                },
            }
        return self._facts

    # ══════════════════════════════════════════════════════════════════════
    # M4 程序记忆 —— 「一般要多久」
    #   数据结构：两条滑窗（单趟 40 / 订单 20）+ 按 SKU 累计吞吐
    #   写入时机：每趟出库 observe_trip()、每单完成 observe_cycle()
    #   失效策略：滑窗自然淘汰 + 漂移检测（偏离窗口均值 >30% 记一次漂移并更新基线）
    #   读取者：派工提示词里的 avg_trip_s / avg_order_s；eta() 估剩余时间
    #   ★ 为什么不按时间过期：策略参数不会「突然失效」，只会随库存搬远、通道变化
    #     缓慢漂移。用漂移判据比用 TTL 更贴近真实退化方式。
    # ══════════════════════════════════════════════════════════════════════

    def observe_trip(self, seconds: float, items: Dict[str, int]) -> None:
        """【M4 写入】一趟出库的耗时与产出。

        漂移检测：新样本偏离「窗口均值」超过 30% 就记一次 drift，
        并把旧均值存进 _baseline_trip 留作对照 —— 说明世界模型（距离/可达性）变了。
        注意记的是**漂移事件次数**而不是直接覆盖均值：单次异常可能是偶发，事件可累计观察。
        """
        if seconds <= 0:
            return
        if self._trips:
            mean = sum(self._trips) / len(self._trips)
            # 漂移检测：单趟耗时偏离均值 30% 以上，说明世界模型过时了（库存变远/被搬动）
            if mean > 0 and abs(seconds - mean) / mean > self.drift_threshold:
                self.drift_events += 1
                self._baseline_trip = mean
        self._trips.append(seconds)
        for k, v in items.items():
            self._per_sku[k] = self._per_sku.get(k, 0) + v

    def observe_cycle(self, seconds: float) -> None:
        """【M4 写入】整单周期（只在 done 且无异常时记，避免失败单拉偏均值）。"""
        if seconds > 0:
            self._cycle.append(seconds)

    def estimate_trip(self) -> float:
        """【M4 读取】单趟出库预期耗时。冷启动用 30 秒兜底，之后用滑窗均值。"""
        return sum(self._trips) / len(self._trips) if self._trips else 30.0

    def estimate_cycle(self) -> float:
        """【M4 读取】整单周期估计。冷启动 90 秒兜底。"""
        return sum(self._cycle) / len(self._cycle) if self._cycle else 90.0

    def eta(self, remaining_items: int) -> float:
        """【M4 读取】按当前吞吐估个剩余时间，给派工权重当先验。"""
        if remaining_items <= 0:
            return 0.0
        return self.estimate_cycle() * remaining_items / max(1, sum(self._per_sku.values()) or remaining_items)

    # ══════════════════════════════════════════════════════════════════════
    # 汇总 / 提示词上下文（只读，不改变任何一级的状态）
    # ══════════════════════════════════════════════════════════════════════

    def summary(self) -> dict:
        """【面板/接口】五级记忆的实时体检：条数、版本、漂移次数。

        这一份数据就是「记忆是否健康」的仪表盘：m3_rebuilds 长期为 0 说明世界没动过，
        m4_drift 持续增长说明最近耗时异常、需要人工看是不是布局变了。
        """
        return {
            "m0_frames": len(self._frames),                                  # 恒为 ≤2
            "m0_delta": self.delta(),
            "m1_orders": len(self._working),                                 # 应等于在执订单数
            "m2_episodes": len(self.episodes),                               # ≤24
            "m2_failures": sum(1 for e in self.episodes if e["status"] != "done"),
            "m3_version": self._facts_version,
            "m3_rebuilds": self.facts_rebuilds,
            "m4_trips": len(self._trips),                                    # ≤40
            "m4_avg_trip": round(self.estimate_trip(), 1),
            "m4_avg_cycle": round(self.estimate_cycle(), 1),
            "m4_drift": self.drift_events,
        }

    def context_for_dispatch(self) -> dict:
        """【进提示词】只把 M4 的两个均值给模型 —— 数值越少，模型越不容易编。"""
        return {
            "avg_trip_s": round(self.estimate_trip(), 1),
            "avg_order_s": round(self.estimate_cycle(), 1),
        }

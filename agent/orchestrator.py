"""决策层：收到命令 → 拆任务 → 派活给穿梭车 / 机械臂 / 人形机器人。

分工原则（答辩时可以直接讲）：
  · 语言理解  交给大模型：一句话 → 结构化需求 {SKU: 件数}
  · 任务编排  交给代码：需求 → 取货任务 → 设备分配 → 时序约束
  · 执行      交给要素自己的状态机

为什么不让大模型直接点名「让 AGV-2 去 R17」？
因为设备忙闲、货位库存、通道可达性每一帧都在变，让模型盯着实时状态派活
既慢又容易派错（派给正忙的车、派去没货的架）。模型做它擅长的意图理解，
调度器做它擅长的约束满足。

运力不足时靠什么撑住吞吐（这是本模块的核心）：
  1. 全局派工：不是「给这个任务找台车」，而是把所有空闲车 × 所有待派任务
     摆成一张代价表，按「车→货架」的距离从小到大配对，短边先配。
     局部贪心会派远处的车，全局配对不会。
  2. 订单箱有容量：装满 6 件就先出库一趟，人形机器人不用等整单齐套，
     避免「几十件货压在工位上、机器人干站着」。
  3. 预置：只要工位还有在途货物，就先调一台机器人到工位旁待命，
     货一到就抓箱，省掉一个来回。
  4. 机械臂不等车：谁先到先拣谁，缓存里有货就立刻开工。

── 托底规则清单（任务失败 / 卡住时，谁在哪里兜底）────────────────────────
  #0 硬超时          tick()              整单超过 ORDER_TIMEOUT=300s 直接中止
  #1 停滞判定        _stalled()          没有待派任务、缓存空、无在途、臂也停了，却还缺件
  #2 四档处置        _try_repair()       先重试 → 再重规划 → 再降级 → 最后中止；模型给建议，规则定执行
  #3 诊断宽限        _try_repair()       归因未回来时给 REPAIR_GRACE=14s 窗口，窗口内不误杀
  #4 修复止损        _try_repair()       同一单累计修复 >3 次仍无进展 → 主动中止，不再试错
  #5 重规划          _replan()           保留已派车任务，只按当前真实库存重算缺口
  #6 降级收口        _try_repair()/_delivered()  缺件不再等，把已有货送出后 partial 结单
  #7 中止回滚        _abort()            清工位归属、余料退回货架、写历史、关记忆
  #8 公平保底        _assign_shuttles()  每个在执订单至少保一台车，避免先开工者吃满运力
  #9 缺料优先        _fills_gap()        不补缺口的一趟 +40m 惩罚，避免车去拉「已经够数」的 SKU
  #10 空箱/无货      _delivered()/_assign_shuttles()  空箱忽略、库存不足的趟标记 skip 而非硬派
  #11 干净工位        _pick_station()     只接缓存/在途/归属全空的工位，防止跨单串料

  ★ 分工：模型只出「归因 + 处置建议」，执行哪种托底、什么时候止损，全在本文档的代码里。
"""

from __future__ import annotations

from .operations import Receiving, plan_picks, split_order
import math
import re
from typing import Dict, List, Optional, Tuple

from sim.world import ARM_PICK_TIME, BIN_CAPACITY, SKU_COLORS, TOTE_CAPACITY, World

CN_NUM = {"一": 1, "二": 2, "两": 2, "三": 3, "四": 4, "五": 5,
          "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}

#: 托底 #3 的诊断宽限：订单停滞但归因还没回来时，等模型的窗口（仿真秒）。
#: 为什么需要：模型一次往返 1–3 秒，而停滞判定是每帧都在算的；
#: 没有这段缓冲，会在模型回话之前就把订单误判成「不可完成」。
REPAIR_GRACE = 14.0


def parse_requirements(text: str) -> Dict[str, int]:
    """从自然语言里抠出「哪个 SKU 要几件」。支持 3 件 SKU-A / SKU-A×2 两种写法。"""
    req: Dict[str, int] = {}

    for m in re.finditer(r"(\d+|[一二两三四五六七八九十])\s*(?:件|个|箱)?\s*(?:的)?\s*SKU\s*[-_]?\s*([A-Za-z])", text):
        raw, sku = m.group(1), m.group(2).upper()
        qty = int(raw) if raw.isdigit() else CN_NUM.get(raw, 1)
        req[sku] = req.get(sku, 0) + qty

    for m in re.finditer(r"SKU\s*[-_]?\s*([A-Za-z])\s*(?:[×xX*]|乘以)\s*(\d+|[一二两三四五六七八九十])", text):
        raw, sku = m.group(2), m.group(1).upper()
        qty = int(raw) if raw.isdigit() else CN_NUM.get(raw, 1)
        if sku not in req:
            req[sku] = qty

    return {k: v for k, v in req.items() if v > 0}


class Orchestrator:
    #: 托底 #0：整单硬超时（仿真秒）。再慢的单也不能无限占着工位，
    #: 这是「最后一道闸」——前面所有修复手段失效时，至少保证资源能被释放。
    ORDER_TIMEOUT = 300.0

    def __init__(self, world: World, agent=None):
        self.w = world
        self.strict_items = False
        self.parallel = False
        self.receiving = Receiving()
        self.station_units = {st.id: 0 for st in world.stations}
        self.delivered_by_sku: Dict[str, int] = {}
        self.agent = agent                # 决策顾问（可为 None，此时全走规则）
        self.log: List[dict] = []
        self.orders: List[dict] = []      # 正在执行的订单（每个绑定一个工位）
        self.history: List[dict] = []     # 已结束的订单，给面板看
        self.queue: List[str] = []        # 工位不够时排队的命令
        self.stats = {
            "done": 0, "failed": 0, "partial": 0,
            "last_cycle": 0.0, "total_time": 0.0,
            "items": 0, "trips": 0, "repaired": 0,
        }
        self._seq = 0
        self._last_shortage = -1
        self._marks: Dict[str, tuple] = {}
        self._last_t = 0.0
        self.last_advice: Optional[dict] = None
        self.think("待命", "plan")
        self.think("收到命令后我会：拆需求 → 全局派车取货 → 机械臂不断拣选 → 机器人分批出库", "plan")
        self.think(f"两个工位可并行；订单箱容量 {BIN_CAPACITY} 件，装满就出库一趟", "plan")

    # ---------------------------------------------------------------- 日志

    def think(self, text: str, kind: str = "plan") -> None:
        self.log.append({"t": round(self.w.time, 2), "kind": kind, "text": text})
        if len(self.log) > 160:
            self.log = self.log[-160:]

    # ---------------------------------------------------------------- 命令

    def submit(self, text: str) -> dict:
        text = (text or "").strip()
        if not text:
            return {"ok": False, "error": "命令为空"}

        # 纯规则模式在工位检查前验证，避免忙碌时把无效命令排进队列。
        if self.agent is None or not self.agent.enabled:
            candidate = parse_requirements(text)
            if not candidate or any(k not in SKU_COLORS for k in candidate) or sum(candidate.values()) > 30:
                return {'ok': False, 'error': '请输入有效订单：SKU-A到SKU-E，正整数，总量不超过30件'}

        res = self._start(text)
        if res.get("ok"):
            return res

        if not res.get('waiting'):
            return res

        self.queue.append(text)
        self.think(f"没有空闲工位，命令排队中（第 {len(self.queue)} 位）", "warn")
        return {"ok": True, "queued": True, "position": len(self.queue)}

    def _start(self, text: str) -> dict:
        sid = self._pick_station()
        if sid is None:
            return {"ok": False, "waiting": True, "error": "工位忙"}

        req: Dict[str, int] = {}
        source = "规则解析"
        priority = "normal"
        note = ""
        if self.agent is not None:
            got = self.agent.understand(text, self.w)
            if got and (not self.strict_items or got["req"] == parse_requirements(text)):
                req = got["req"]
                source = got["source"]
                priority = got.get("priority", "normal")
                note = got.get("note", "")
        if not req:
            req = parse_requirements(text)
        if not req:
            return {'ok': False, 'error': '没有识别到商品数量，请输入：取 2 件 SKU-A'}
        if any(k not in SKU_COLORS or not isinstance(v, int) or v < 1 for k,v in req.items()):
            return {'ok': False, 'error': '只支持 SKU-A 到 SKU-E，数量必须为正整数'}
        if sum(req.values()) > 30:
            return {'ok': False, 'error': '单次订单总量不能超过30件'}

        stations = [sid]
        if self.parallel:
            tasks = plan_picks(self.w, req, stations, self._reserved())
        else:
            tasks = self._plan_tasks(req, sid)
        if not tasks:
            self.think("仓库里找不到对应库存，命令无法执行", "warn")
            return {"ok": False, "error": "无可用库存"}

        self._seq += 1
        oid = f"#{self._seq:03d}"
        total = sum(req.values())
        order = {
            "id": oid,
            "text": text,
            "req": req,
            "shipped": {},          # 已经出库的件数，分批累加
            "station": sid,
            "status": "running",
            "started": round(self.w.time, 2),
            "elapsed": 0.0,
            "idle_s": 0.0,
            "priority": priority,
            "source": source,
            "note": note,
            "degrade": False,
            "tasks": tasks,
        }
        self.orders.append(order)
        order["stations"] = stations
        for lane in self._lanes(order):
            self.w.station(lane["station"]).order_id = oid
            self.station_units[lane["station"]] += sum(lane["req"].values())
        self._marks[oid] = self._progress_key(order)
        if self.agent is not None:
            self.agent.bind(order, self.w)

        self.think(f"收到命令：「{text}」", "plan")
        self.think(f"解析需求：{'、'.join(f'SKU-{k}×{v}' for k, v in req.items())}，共 {total} 件　（{source}）", "plan")
        if note:
            self.think(f"大模型备注：{note}", "llm")
        if priority != "normal":
            self.think(f"优先级判定：{priority}（较高权重参与派工竞争）", "llm")
        allocation = "、".join(f"{lane['station']} {sum(lane['req'].values())} 件"
                               for lane in self._lanes(order))
        self.think(f"订单 {oid} 分配至 {allocation}，共 {len(tasks)} 趟取货", "plan")
        if len(tasks) > len(self.w.shuttles):
            self.think(
                f"运力提醒：{len(tasks)} 趟任务只有 {len(self.w.shuttles)} 台车，"
                f"按距离接力，先到的先卸",
                "warn",
            )
        return {"ok": True, "order": order}

    def _reserved(self) -> Dict[Tuple[str, str], int]:
        """别的订单已经「认领」但还没装车的库存。

        不扣掉这部分，两单会照着同一份库存各自规划，后规划的那单到了货架前
        才发现货被拉走了 —— 任务只能跳过，订单永远差几件。
        """
        res: Dict[Tuple[str, str], int] = {}
        for o in self.orders:
            for t in o["tasks"]:
                sid = t["shuttle"]
                if sid in ("skip", "drop") or t.get("_loaded"):
                    continue
                if sid is not None:
                    s = self.w.shuttle(sid)
                    # 已经装车的不用留：库存早就在装载那一刻扣掉了
                    if s is None or s.phase not in ("to_rack", "loading"):
                        continue
                for k, v in t["items"].items():
                    key = (t["rack"], k)
                    res[key] = res.get(key, 0) + v
        return res

    def _plan_tasks(self, req: Dict[str, int], station_id: str) -> List[dict]:
        """需求 → 取货任务。

        两条优化都是 agent 该做的判断，不是简单的「有货就派」：
          1. 就近原则：优先选离工位近的货架，减少穿梭车空跑；
          2. 同架合并：一个货架上能凑齐的多个 SKU 合成一趟，少跑一次。
        """
        st = self.w.station(station_id)
        ref = st.bin_pos if st else (0.0, 0.0)
        reserved = self._reserved()

        demand: Dict[str, Dict[str, int]] = {}
        for sku, qty in req.items():
            remaining = qty
            cands = sorted(
                self.w.racks_with(sku, 1),
                key=lambda r: math.hypot(r.port[0] - ref[0], r.port[1] - ref[1]),
            )
            for rack in cands:
                if remaining <= 0:
                    break
                already = demand.get(rack.id, {})
                if sum(already.values()) >= TOTE_CAPACITY:
                    continue        # 一个料箱装满了，这趟不再加
                avail = (
                    rack.stock.get(sku, 0)
                    - already.get(sku, 0)
                    - reserved.get((rack.id, sku), 0)
                )
                if avail <= 0:
                    continue
                take = min(avail, remaining, TOTE_CAPACITY - sum(already.values()))
                demand.setdefault(rack.id, {})[sku] = already.get(sku, 0) + take
                remaining -= take
            if remaining > 0:
                self.think(f"SKU-{sku} 库存不足，缺 {remaining} 件", "warn")

        tasks = []
        for rid, items in demand.items():
            rack = self.w.rack(rid)
            if rack is None:
                continue
            d = math.hypot(rack.port[0] - ref[0], rack.port[1] - ref[1])
            tasks.append({"rack": rid, "items": items, "shuttle": None, "dist": d})
        tasks.sort(key=lambda t: t["dist"])
        # 给每趟任务一个稳定编号，模型只认编号，不认坐标
        for i, t in enumerate(tasks, 1):
            t["id"] = f"T{i}"
        return tasks

    def _progress_key(self, order: dict) -> tuple:
        """进度指纹：出库量 + 工位缓存 + 在途量。不变就说明这单没在动。

        三个分量各自对应一种「还活着」的证据：
          shipped  已出库 —— 有货交出去，说明人形机器人在跑；
          totes    工位缓存 —— 有货到站，说明穿梭车在跑；
          bin_items 订单箱 —— 有货在拣，说明机械臂在跑。
        三个都不动 = 整条流水线停摆，这时才累加 idle_s（见 tick()）；
        这个指纹同时被用作「修复去重戳」，防止同一个卡点每帧都算一次修复。
        """
        if "_lanes" in order:
            return tuple(self._progress_key(lane) for lane in order["_lanes"])
        st = self.w.station(order["station"])
        totes = sum(st.totes.values()) if st else 0
        binit = sum(st.bin_items.values()) if st else 0
        shipped = sum(order.get("shipped", {}).values())
        return (shipped, totes, binit)

    @staticmethod
    def _lanes(order):
        return order.get("_lanes") or [order]

    def _available_stations(self):
        ids = [st.id for st in self.w.stations if not (st.order_id or st.totes or st.bin_items)
               and not any(s.job_station == st.id for s in self.w.shuttles)
               and not any(h.job_station == st.id and h.carrying for h in self.w.humanoids)]
        if self.parallel:
            ids.sort(key=self.station_units.get)
        return ids

    def _pick_station(self):
        free = self._available_stations()
        return free[0] if free else None

    def _prepare_batch(self):
        """短暂合批。同批两单各用一站，单笔大单再分站并行。"""
        if not self.parallel or len(self.orders) != 1 or self.queue:
            return
        order = self.orders[0]
        units = sum(order["req"].values())
        if units <= BIN_CAPACITY or "_lanes" in order or any(t["shuttle"] for t in order["tasks"]):
            return
        free = self._available_stations()
        if not free:
            return
        if self.w.time - order["started"] < 0.2:
            return True
        stations = [order["station"], free[0]]
        tasks = plan_picks(self.w, order["req"], stations, {})
        if not tasks:
            return
        order["tasks"] = tasks
        order["stations"] = stations
        order["_lanes"] = split_order(order, stations)
        self.w.station(free[0]).order_id = order["id"]
        moved = sum(order["_lanes"][1]["req"].values())
        self.station_units[stations[0]] -= moved
        self.station_units[stations[1]] += moved
        self.think(f"{order['id']} 双工位并行 · {stations[0]} {units-moved} 件 · {stations[1]} {moved} 件", "plan")

    def _release(self, order):
        for lane in self._lanes(order):
            st = self.w.station(lane["station"])
            if st is None or st.order_id != order["id"]:
                continue
            st.order_id = None
            self._clear_station(st)
            for h in self.w.humanoids:
                if h.job_station == st.id and h.phase in ("stand", "to_stand", "to_bin", "pick_bin"):
                    h.phase = "return"
                    self.w._go(h, h.home)

    # ---------------------------------------------------------------- 每帧

    def tick(self) -> None:
        self._consume_events()
        if self.agent is not None:
            self.agent.frame(self.w, self)

        now = self.w.time
        dt = now - self._last_t
        self._last_t = now
        if dt <= 0 or dt > 1.0:
            dt = 1.0 / 60.0

        for o in list(self.orders):
            if o["status"] != "running":
                continue
            o["elapsed"] = round(self.w.time - o["started"], 2)
            # 停滞计时：进度指纹没变就累加，变了就归零
            # · 指纹相同 → 这一帧和上一帧相比毫无推进，idle_s 累加，给归因做触发条件
            # · 指纹变化 → 只要有任何一点进展（到了 1 件货、拣了 1 件）就清零，避免「慢但活着」被误判
            key = self._progress_key(o)
            if key != self._marks.get(o["id"]):
                self._marks[o["id"]] = key
                o["idle_s"] = 0.0
            else:
                o["idle_s"] = round(o.get("idle_s", 0.0) + dt, 2)

            if self.agent is not None:
                self.agent.observe(o, self.w)

            if o["elapsed"] > self.ORDER_TIMEOUT:
                o['_confirmed_cause'] = 'timeout'
                self._abort(o, "超时")
                continue

        # 出入库并发时先为入库保留一辆车，空余运力继续分配。
        if self.receiving.pending and not any(s.phase in ("to_receive", "receiving", "to_store", "storing")
                                              for s in self.w.shuttles):
            self.receiving.dispatch(self, one=True)
        if not self._prepare_batch():
            self._assign_shuttles()
        self.receiving.dispatch(self)

        for o in list(self.orders):
            if o["status"] != "running":
                continue
            for lane in self._lanes(o):
                if lane["status"] == "running":
                    self._dispatch_arm(lane)
                    self._dispatch_humanoid(lane)
            # 托底漏斗（每帧对每个在跑订单走一次）：
            #   _stalled()     → 判「还有没有货能来」，能来就继续等
            #   _try_repair()  → 真卡住了：先问模型归因，再按 retry/replan/degrade/abort 处置
            #   返回 False     → 连降级都没意义（如模型未启用），直接中止并退回工位
            if "_lanes" in o:
                active = [lane for lane in o["_lanes"] if lane["status"] == "running"]
                if active and all(self._stalled(lane) for lane in active):
                    self._abort(o, "分站拣货缺料，已停止未完成任务")
                continue
            if self._stalled(o):
                # 不再直接中止：先让 agent 归因，能救就救
                if not self._try_repair(o):
                    self._abort(o, "库存不足，剩余件数无法凑齐")
                continue

        for gone in [oid for oid in self._marks if all(o["id"] != oid for o in self.orders)]:
            self._marks.pop(gone, None)

        self.orders = [o for o in self.orders if o["status"] == "running"]

        # 有工位空出来就接队列里的下一条
        while self.queue and len(self.orders) < len(self.w.stations):
            if not self._available_stations():
                break
            if not self._start(self.queue[0]).get("ok"):
                break
            self.queue.pop(0)

    # ---------------------------------------------------------------- 修复（托底 #2–#6）
    # 这里是「任务失败 / 卡住」的总闸门。四档处置按代价递增，能低档解决的不上升：
    #
    #   档位   动作      触发条件（模型的 cause）              代价
    #   ──────────────────────────────────────────────────────────────
    #   1 档   retry     任务被静默跳过、货架又有货了           重跑几趟，最便宜
    #   2 档   replan    库存/距离变了，原任务表已不可行        重算缺口，不改承诺
    #   3 档   degrade   缺口根本补不上（库存被抽干）           少交件，保交付
    #   4 档   abort     判定不可完成（或修了 >3 次仍无进展）    释放资源，认赔
    #
    # 三个不变量（顺序不能反）：
    #   · 先判「是不是真卡住」——_stalled() 已经确认没有货能来，这里才处置；
    #   · 模型只给建议，动作由本函数执行；模型不可用时返回 False，退回中止；
    #   · 每档动作必须幂等：同一卡点反复触发时，按进度指纹去重，不重复计数。

    def _try_repair(self, order: dict) -> bool:
        """让 agent 给出归因与动作；返回 True 表示已采取措施，别中止。

        没有 agent（纯规则模式）时保持旧行为：直接中止。
        """
        if self.agent is None or not self.agent.enabled:
            return False

        if order.get("degrade"):
            # 托底 #6 降级中：不再追问模型，也不再改计划。
            # 只做一件事——等工位把手上的货走完（缓存/箱内/在途任一非空就继续等），
            # 彻底空了才按现状结单，避免「降级之后又被判停滞」的循环中止。
            st = self.w.station(order["station"])
            if st is not None and (st.totes or st.bin_items or self._incoming(order, st)):
                return True
            self._finish_partial(order, "降级完成：工位已清空，缺件部分未交付")
            return True

        verdict = self.agent.diagnose(order, self)
        if not verdict:
            # 托底 #3 诊断宽限：归因还没回来时先不动手。
            # 窗口内（idle_s < REPAIR_GRACE）当作「正在抢救」；超出窗口仍无结论，
            # 说明模型这条路走不通，返回 False 让上层按规则中止。
            if order.get("idle_s", 0.0) < REPAIR_GRACE:
                return True
            return False
        action = verdict["action"]

        # 已经在降级模式里：后续每一帧都会被判成"还缺"，那不算新的修复动作
        if action == "degrade" and order.get("degrade"):
            return True

        # 修复次数只在"世界状态确实变了、才重新记一次"，否则同一处卡点会被重复计数
        # 去重戳 = (动作, 进度指纹)：同一个动作在同一进度上重复出现，说明它没生效，
        # 不该把 repairs 刷爆（早期版本每帧 +1，几秒就冲到上限把好单砍了）。
        stamp = self._progress_key(order)
        marks = order.setdefault("_did", {})
        if marks.get(action) != stamp:
            marks[action] = stamp
            self.stats["repaired"] += 1
            order["repairs"] = order.get("repairs", 0) + 1
            self.agent.memory.note_repair(order['id'], action, verdict['reason'], self.w.time)

        self.think(
            f"{order['id']} 停滞 {order.get('idle_s', 0):.0f}s，"
            f"归因＝{verdict['cause']}，处置＝{action}：{verdict['reason']}",
            "llm",
        )
        # 同一单反复修不好，说明判断有偏差 —— 止损比继续试错更划算
        # 托底 #4：repairs > 3 是「止损线」，不是成功率指标。到线就中止，避免无限占工位。
        if order.get("repairs", 0) > 3 and action != "abort":
            self._abort(order, f"连续 {order['repairs']} 次修复无效（{verdict['cause']}）")
            return True
        if action == "abort":                       # 4 档：模型判定不可完成，直接回滚
            self._abort(order, f"{verdict['cause']}：{verdict['reason']}")
            return True
        if action == "degrade":                     # 3 档：放弃缺件，现有货物先出库
            order["degrade"] = True
            self.think(f"{order['id']} 转入降级模式：现有货物先出库，缺件部分交付", "warn")
            return True
        if action == "replan":                      # 2 档：保留已派车任务，只重算缺口
            if self._replan(order):
                return True
            # 重排也算不出可行任务（库存真的空了）→ 不要再等，直接中止
            self._abort(order, f"{verdict['cause']}：{verdict['reason']}")
            return True
        if action == "retry":                       # 1 档：把被跳过的任务重新放回待派队列
            n = 0
            for t in order["tasks"]:
                if t["shuttle"] not in ("skip", "drop"):
                    continue
                rack = self.w.rack(t["rack"])
                if rack is None:
                    continue
                if all(rack.stock.get(k, 0) >= v for k, v in t["items"].items()):
                    t["shuttle"] = None
                    n += 1
            if n:
                self.think(f"{order['id']} 重新放回 {n} 趟任务，看这轮能不能接上", "plan")
                return True
            self._abort(order, f"{verdict['cause']}：{verdict['reason']}")
            return True
        return False

    def _finish_partial(self, order: dict, reason: str) -> None:
        """托底 #6 降级收口：承认只能交这么多，把工位交还干净，别让它一直占着。

        与 _abort 的区别只在「记成什么」：partial 是「交了 26/30 件」，
        failed 是「一件没交成」。两者都必须走同一套回滚动作，否则工位会残料。
        """
        if self.agent is not None:
            order['_outcome_evidence'] = self.agent.memory.outcome_evidence(order)
        order["status"] = "partial"
        order["reason"] = reason
        cycle = round(self.w.time - order["started"], 2)
        order["elapsed"] = cycle
        self.stats["partial"] = self.stats.get("partial", 0) + 1
        self.stats["last_cycle"] = cycle
        self.stats["total_time"] += cycle
        shipped = sum(order.get("shipped", {}).values())
        self.think(
            f"订单 {order['id']} 部分交付：{shipped}/{sum(order['req'].values())} 件，{reason}",
            "warn",
        )
        self._release(order)
        self.orders = [o for o in self.orders if o is not order]
        self.history.append(order)
        self.history = self.history[-6:]
        if self.agent is not None:
            self.agent.close(order, self.w)

    def _replan(self, order: dict) -> bool:
        """托底 #5 按当前真实库存重排剩余任务，丢掉旧的未派任务。

        关键在「保留什么」：
          keep = 已经派了车的任务（在途货物不能凭空消失，否则货到了没人认）；
          fresh = 按 _remaining() 的缺口重新规划（已经到工位的货不重复取）。
        返回 False 表示按现状根本排不出任务，由调用方决定中止。
        """
        st = self.w.station(order["station"])
        if st is None:
            return False
        left = self._remaining(order)
        if not left:
            return False
        keep = [t for t in order["tasks"] if t["shuttle"] not in (None, "skip", "drop")]
        fresh = self._plan_tasks(left, order["station"])
        if not fresh:
            return False
        for i, t in enumerate(fresh, 1):
            t["id"] = f"R{i}"
        order["tasks"] = keep + fresh
        desc = "、".join(f"SKU-{k}×{v}" for k, v in left.items())
        self.think(f"{order['id']} 重排剩余需求（{desc}），新增 {len(fresh)} 趟任务", "plan")
        return True

    def _consume_events(self) -> None:
        for ev in self.w.drain_events():
            if ev["type"] == "stored":
                self.receiving.arrive(self, ev)
            elif ev["type"] == "tote_arrived":
                items = "、".join(f"SKU-{k}×{v}" for k, v in ev["items"].items())
                self.think(f"{ev['by']} 抵达工位 {ev['station']}，卸下 {items}", "event")
            elif ev["type"] == "tote_returned":
                items = "、".join(f"SKU-{k}×{v}" for k, v in ev["items"].items())
                self.think(
                    f"{ev['by']} 送来上一单的余货 {items}，退回 {ev['rack']}，不混入当前订单",
                    "warn",
                )
            elif ev["type"] == "surplus_returned":
                items = "、".join(f"SKU-{k}×{v}" for k, v in ev["items"].items())
                self.think(f"工位 {ev['station']} 备料余量 {items} 退回 {ev['rack']}", "warn")
            elif ev["type"] == "bin_delivered":
                items = "、".join(f"SKU-{k}×{v}" for k, v in ev["items"].items())
                self._delivered(ev["station"], items, ev["by"], ev["items"])

    # ---------------------------------------------------------------- 出库结算

    def _remaining(self, o: dict) -> Dict[str, int]:
        shipped = o.get("shipped", {})
        st = self.w.station(o["station"])
        bin_items = st.bin_items if st else {}
        out = {}
        for k, v in o["req"].items():
            left = v - shipped.get(k, 0) - bin_items.get(k, 0)
            if left > 0:
                out[k] = left
        return out

    def _delivered(self, station_id: str, items: str, by: str, got: Dict[str, int]) -> None:
        """出库结算：这是「一件货真正算交付」的唯一入口，也是所有对账的基准。

        三道托底都在这里：
          · 空箱（got 为空）直接忽略，绝不当成功 —— 否则「零件送达」会被算成完成；
          · 降级模式下不再等齐套，货走完就 partial 结单（托底 #6 的收口端）；
          · 只有需求全部满足才置 done，其余一律记「还差几件」继续等。
        """
        station = self.w.station(station_id)
        order = next((o for o in self.orders if station and station.order_id == o["id"]), None)
        if order is None:
            return
        if not got:
            # 托底 #10：空箱一律不算交付。早期把它当成功，导致「送了 0 件却结单」
            self.think(f"{by} 交回空箱，忽略", "warn")
            return

        shipped = order.setdefault("shipped", {})
        for k, v in got.items():
            shipped[k] = shipped.get(k, 0) + v
            self.delivered_by_sku[k] = self.delivered_by_sku.get(k, 0) + v
        lane = next(part for part in self._lanes(order) if part["station"] == station_id)
        if lane is not order:
            for k, v in got.items():
                lane["shipped"][k] = lane["shipped"].get(k, 0) + v
            if lane["shipped"] == lane["req"]:
                lane["status"] = "done"
                self._release(lane)
        self.stats["trips"] += 1
        order['_delivery_trips'] = order.get('_delivery_trips', 0) + 1
        self.stats["items"] += sum(got.values())

        # 单趟耗时先留在当前订单，终态时与历史证据一起持久化。
        t0 = lane.get("_bin_t")
        if self.agent is not None and t0 is not None:
            self.agent.on_trip(round(self.w.time - t0, 2), got, order)
        lane.pop("_bin_t", None)

        done = all(shipped.get(k, 0) >= v for k, v in order["req"].items())
        st = self.w.station(station_id)

        if not done and order.get("degrade") and st is not None:
            # 降级收口（托底 #6 的判定端）：没有在途、没有待派、臂也停了 → 按现状结单
            # 三个条件必须同时成立，否则会把「还在路上的货」判成「已经没货了」
            arm = self.w.arm_of(station_id)
            idle_arm = arm is None or arm.phase != "picking"
            if idle_arm and not self._incoming(order, st) and not any(
                t["shuttle"] is None for t in order["tasks"]
            ):
                self._finish_partial(order, "降级完成：已把工位现有货物送出")
                return

        if not done:
            left = sum(v - shipped.get(k, 0) for k, v in order["req"].items())
            self.think(
                f"{by} 送达出库口：{items}　→ 分批出库，还剩 {left} 件在备货",
                "event",
            )
            return

        order["status"] = "done"
        cycle = round(self.w.time - order["started"], 2)
        order["elapsed"] = cycle
        self.stats["done"] += 1
        self.stats["last_cycle"] = cycle
        self.stats["total_time"] += cycle
        self.think(f"{by} 送达出库口：{items}", "event")
        self.think(
            f"订单 {order['id']} 全部完成：{sum(order['req'].values())} 件、"
            f"{self._trips_of(order)} 趟出库、用时 {cycle:.1f} 秒",
            "done",
        )

        self._release(order)
        self.orders = [o for o in self.orders if o is not order]
        self.history.append(order)
        self.history = self.history[-6:]
        if self.agent is not None:
            self.agent.close(order, self.w)

    def _clear_station(self, st) -> None:
        """回滚动作③：把工位缓存里剩下的料退回最近货架，工位交还干净状态。

        注意两点：
          · 箱内（bin_items）直接丢，不退货架 —— 它已经被拣出、混了 SKU，退回去反而污染库存；
          · 退回目标是「最近的货架」而不是原货架：原货架可能很远，退货不值得再跑一趟，
            且库存在这里只是数量守恒，落在哪个货架不影响后续规划。
        """
        if not st.totes:
            st.bin_items = {}
            return
        left = dict(st.totes)
        st.totes = {}
        st.bin_items = {}
        rack = min(self.w.racks, key=lambda r: math.hypot(r.port[0] - st.x, r.port[1] - st.y))
        for sku, n in left.items():
            rack.stock[sku] = rack.stock.get(sku, 0) + n
        desc = "、".join(f"SKU-{k}×{v}" for k, v in left.items())
        self.think(f"工位 {st.id} 余料 {desc} 退回 {rack.id}", "warn")

    def _trips_of(self, order: dict) -> int:
        return max(1, math.ceil(sum(order["req"].values()) / BIN_CAPACITY))

    def _abort(self, order: dict, reason: str) -> None:
        """托底 #7 中止回滚：判定不可完成即收场，且必须回到「能接下一单」的干净状态。

        回滚四件事（顺序即依赖关系）：
          ① 记终态与原因 —— 先落账，后面的清理动作都以它为前提；
          ② 清工位归属   —— st.order_id=None，槽位立刻回到空闲池；
          ③ 余料退回货架 —— _clear_station()：缓存整批退回最近货架，箱内货随箱处理；
          ④ 关记忆       —— agent.close()：终态写入SQLite，释放短时订单引用。
        任何一步缺失都会留下「退了一半」的中间态：工位占着、料对不上账、下一单接不进来。
        """
        if self.agent is not None:
            order['_outcome_evidence'] = self.agent.memory.outcome_evidence(order)
        order["status"] = "failed"
        order["reason"] = reason
        self.stats["failed"] += 1
        self.think(f"订单 {order['id']} 中止：{reason}", "warn")
        self._release(order)
        self.orders = [o for o in self.orders if o is not order]
        self.history.append(order)
        self.history = self.history[-6:]
        if self.agent is not None:
            self.agent.close(order, self.w)

    def _stalled(self, o: dict) -> bool:
        """托底 #1 不可完成判定：没有任何货还能来、箱里也凑不齐 → 早点收场。

        逐条排除「其实还在动」的可能，全部排除后才判死：
          ① 臂正在拣         → 还在动（in-flight，不能算停滞）
          ② 还有待派任务      → 车可能马上来
          ③ 工位缓存有货      → 机械臂还有得拣
          ④ 订单箱里有货      → 还能凑一批出库
          ⑤ 还有在途（含机器人已抓箱、正在送往出库口） → 最容易被漏掉的一条
        五条全不成立、而需求仍有缺口，才是真的不可完成。
        ★ ⑤ 曾漏算「机器人手上搬箱」导致好单被误杀，修复见 _incoming()。
        """
        st = self.w.station(o["station"])
        if st is None:
            return True
        arm = self.w.arm_of(st.id)
        if arm is not None and arm.phase == "picking":
            return False
        pending = [t for t in o["tasks"] if t["shuttle"] is None]
        if pending or st.totes or st.bin_items:
            return False
        if self._incoming(o, st):
            return False
        return bool(self._remaining(o))

    # ---------------------------------------------------------------- 派车（全局配对）

    def _assign_shuttles(self) -> None:
        idle = [s for s in self.w.shuttles if s.phase in ("idle", "parking")]
        if not idle or not self.orders:
            return

        # 1) 把所有订单的待派任务摊平
        cands: List[Tuple[dict, object, dict, object]] = []
        lanes = [lane for order in self.orders for lane in self._lanes(order)]
        for o in lanes:
            if o["status"] != "running":
                continue
            st = self.w.station(o["station"])
            if st is None:
                continue
            for t in o["tasks"]:
                if t["shuttle"] is not None:
                    continue
                rack = self.w.rack(t["rack"])
                if rack is None:
                    t["shuttle"] = "skip"
                    continue
                if any(rack.stock.get(sku, 0) < n for sku, n in t["items"].items()):
                    # 托底 #10：库存不够的趟**标记 skip 而不是删除**。
                    # 删除等于把这次缺口从账上抹掉，订单会永远缺件还不报错；
                    # 标记后仍留在 tasks 里，等 retry 档（_try_repair）在库存回来时复活它。
                    self.think(f"货架 {rack.id} 库存已不够，跳过这趟", "warn")
                    t["shuttle"] = "skip"
                    continue
                cands.append((o, st, t, rack))

        if not cands:
            return

        # 2) 车 × 任务 的代价表：空驶距离 + 「这趟能不能补上工位的缺料」
        #    派工权重交给 agent（模型）判断，谁急谁缓；代价函数仍是规则说了算。
        advice = None
        if self.agent is not None:
            meta = [
                {
                    "task_id": t["id"],
                    "order": o["id"],
                    "rack": rack.id,
                    "items": dict(t["items"]),
                    "dist": t["dist"],
                    "fills_gap": self._fills_gap(o, st, t),
                }
                for o, st, t, rack in cands
            ]
            advice = self.agent.dispatch_advice(meta, self)
            if advice:
                self.last_advice = advice
                detail = "、".join(f"{k}×{v:.2f}" for k, v in advice["weights"].items())
                self.think(
                    f"派工权重调整 {detail or '无'}｜{advice['reason']}",
                    "llm",
                )
                if advice["defer"]:
                    self.think(f"推迟执行：{'、'.join(advice['defer'])}", "llm")

        weights = (advice or {}).get("weights") or {}
        defer = set((advice or {}).get("defer") or [])
        prio = {"urgent": 1.25, "low": 0.85}

        pairs = []
        for s in idle:
            for o, st, t, rack in cands:
                d = math.hypot(s.x - rack.port[0], s.y - rack.port[1])
                gap = self._fills_gap(o, st, t)
                # 代价 = 空驶距离；不补工位缺口的趟 +40m（托底 #9，避免全去拉已经够数的 SKU）
                cost = d + (0.0 if gap else 40.0)
                if self.parallel:
                    # 兼顾载货路程和已分配的拣选量，先给缺料工位补货。
                    backlog = sum(st.totes.values()) + sum(sum(v.job_qty.values())
                              for v in self.w.shuttles if v.job_station == st.id)
                    cost += t["dist"] + 2 * backlog
                # 订单权重（模型给的 0.5–2.0 × 优先级 0.85/1.25）作为除数：越小越靠前
                w = weights.get(o["id"], 1.0) * prio.get(o.get("priority", "normal"), 1.0)
                if abs(w - 1.0) > 1e-6:
                    cost = cost / max(0.5, min(2.0, w))
                if t["id"] in defer:
                    cost += 200.0          # 推到最后，但不排除
                pairs.append((cost, o["started"], s, o, st, t, rack, d, gap))
        pairs.sort(key=lambda p: (p[0], p[1]))

        # 3) 从最短边开始配，配过的车和任务都不再参与
        # 3) 从最短边开始配，配过的车和任务都不再参与
        used_s, used_t = set(), set()

        def take(pair) -> bool:
            cost, _, s, o, st, t, rack, d, gap = pair
            if s.id in used_s or id(t) in used_t:
                return False
            bay = st.free_bay()
            if bay is None:
                return False
            s.pick_task = t
            s.job_rack = rack.id
            s.job_station = st.id
            s.job_bay = bay
            s.job_qty = dict(t["items"])
            s.job_order = o["id"]
            s.phase = "to_rack"
            s.path = self.w.nav.find_path((s.x, s.y), rack.port)
            st.bay_owner[bay] = s.id
            t["shuttle"] = s.id
            used_s.add(s.id)
            used_t.add(id(t))
            desc = "、".join(f"SKU-{k}×{v}" for k, v in t["items"].items())
            self.think(
                f"{o['id']} 派 {s.id} → {rack.id}（空驶 {d:.1f}m，取 {desc}）",
                "dispatch",
            )
            return True

        # 3a) 公平性：每个在跑、且手上没有车在跑的订单，先保一台。（托底 #8）
        #     不然先开工的单会把 3 台车全占住，另一单的工位一直空着等料。
        #     实测过的故障：两单并行时后开工工位空转 27s，加这条后归零。
        #     注意 committed 只看「非空闲相位」，正在回程的车也算已占用，
        #     否则会给同一单重复保底、另一单还是没车。
        for o in lanes:
            if o["status"] != "running" or len(used_s) >= len(idle):
                continue
            committed = any(
                s.job_order == o["id"] and s.job_station == o["station"] and s.phase not in ("idle", "parking")
                for s in self.w.shuttles
            )
            if committed:
                continue
            for p in pairs:
                if p[3] is o and take(p):
                    break

        # 3b) 余下的车按代价全局配对，谁最省谁先上
        for p in pairs:
            if len(used_s) >= len(idle):
                break
            take(p)

        # 4) 运力不足时把缺口说清楚，别让看的人以为卡住了
        shortage = len(cands) - len(used_s)
        if shortage > 0 and shortage != self._last_shortage:
            self._last_shortage = shortage
            self.think(
                f"运力不足：还有 {shortage} 趟没车接，等这 {len(used_s)} 台回来接力",
                "warn",
            )
        elif shortage <= 0:
            self._last_shortage = 0

    def _fills_gap(self, o: dict, st, t: dict) -> bool:
        """托底 #9 这趟带回来的货，是不是工位正缺的？

        运力不足时这一条比「离得近」更重要：车都去拉已经够数的 SKU，
        工位就会一直缺那一两种料，机械臂干等着，整条线空转。

        判定口径（要算全「已经在路上」的量，否则会把重复的货当成缺口）：
            left = 需求 - 已出库 - (缓存 + 箱内 + 本单在途/在装)
        left > 0 说明这趟能补上缺口 → 代价里免掉 40m 惩罚。
        """
        for sku, qty in t["items"].items():
            have = st.totes.get(sku, 0) + st.bin_items.get(sku, 0)
            for s in self.w.shuttles:
                if s.job_station != st.id or s.job_order != o["id"]:
                    continue
                if s.load:
                    have += s.load.get(sku, 0)
                elif s.phase in ("to_rack", "loading"):
                    have += s.job_qty.get(sku, 0)
            left = o["req"].get(sku, 0) - o.get("shipped", {}).get(sku, 0) - have
            if left > 0:
                return True
        return False

    # ---------------------------------------------------------------- 机械臂

    def _dispatch_arm(self, o: dict) -> None:
        st = self.w.station(o["station"])
        if st is None or not st.totes:
            return
        arm = self.w.arm_of(st.id)
        if arm is None or arm.phase != "idle":
            return

        free = BIN_CAPACITY - sum(st.bin_items.values())
        if free <= 0:
            return

        # 缓存里哪个 SKU 缺口最大就先拣哪个，减少臂的换手次数
        need: Dict[str, int] = {}
        for sku, have in st.totes.items():
            left = o["req"].get(sku, 0) - o.get("shipped", {}).get(sku, 0) - st.bin_items.get(sku, 0)
            if left > 0 and have > 0:
                need[sku] = left

        if need:
            sku = max(need, key=lambda k: (need[k], st.totes.get(k, 0)))
            n = min(st.totes.get(sku, 0), need[sku], free)
        elif o.get("degrade") and st.totes:
            # 降级模式：订单已不再需要的余料也一并拣出去，别压在缓存里等退仓
            sku = max(st.totes, key=lambda k: st.totes[k])
            n = min(st.totes.get(sku, 0), free)
        else:
            return
        if n <= 0:
            return
        arm.phase = "picking"
        arm.job_sku = sku
        arm.job_items = n
        arm.timer = ARM_PICK_TIME
        arm.job_from = st.bays[0]
        self.think(
            f"{arm.id} @ {st.id} 拣选 SKU-{sku}×{n}（{ARM_PICK_TIME}s/件，箱内 {sum(st.bin_items.values())}/{BIN_CAPACITY}）",
            "dispatch",
        )

    # ---------------------------------------------------------------- 人形机器人

    def _bin_ready(self, o: dict, st) -> bool:
        """订单箱能不能发车。正常情况要「装满 6 件」或「剩下的货都在箱里了」。

        三种放行条件（后两条是托底，避免箱里那点货永远出不去）：
          ① 降级模式：箱里有什么就送什么，不再等齐套；
          ② 已齐套：剩余需求都能被箱内覆盖 → 直接走；
          ③ 收尾：没车在路上、没待派任务、臂也停了 → 箱里有多少先出多少。
        """
        if not st.bin_items:
            return False
        if o.get("degrade"):
            return True          # 降级模式：箱里有什么就送什么
        total = sum(st.bin_items.values())
        if total >= BIN_CAPACITY:
            return True
        shipped = o.get("shipped", {})
        for k, v in o["req"].items():
            if v - shipped.get(k, 0) > st.bin_items.get(k, 0):
                break
        else:
            return True
        # 收尾：没有车在路上、也没有待派任务、臂也停下来了 → 箱里有多少先出多少
        arm = self.w.arm_of(st.id)
        if arm is not None and arm.phase == "picking":
            return False
        if any(t["shuttle"] is None for t in o["tasks"]):
            return False
        return not self._incoming(o, st)

    def _incoming(self, o: dict, st) -> bool:
        """还有货正在往这个工位来：缓存里有、车在路上，或箱子正被搬去出库口。"""
        if st.totes:
            return True
        if any(s.job_station == st.id and s.job_order == o["id"] for s in self.w.shuttles):
            return True
        return any(
            h.job_station == st.id and h.carrying and h.phase in ("to_dock", "deliver")
            for h in self.w.humanoids
        )

    def _dispatch_humanoid(self, o: dict) -> None:
        st = self.w.station(o["station"])
        if st is None:
            return

        ready = self._bin_ready(o, st)
        # 只有「还在工位这边忙」的机器人才算占位；已经在送箱路上的不挡别人来预置
        assigned = [
            h for h in self.w.humanoids
            if h.job_station == st.id and h.phase in ("to_bin", "pick_bin", "to_stand", "stand")
        ]

        # 这个工位已经有机器人负责
        if assigned:
            h = assigned[0]
            if ready and h.phase in ("stand", "to_stand"):
                h.phase = "to_bin"
                h.path = self.w.nav.find_path((h.x, h.y), st.bin_pos)
                o["_bin_t"] = self.w.time
                self.think(f"{o['id']} 箱已备齐，{h.id} 就地取箱直接出库", "dispatch")
            return

        idle = [h for h in self.w.humanoids if h.phase == "idle"
                or (self.parallel and h.phase == "return")]
        if not idle:
            return
        near = min(idle, key=lambda x: math.hypot(x.x - st.bin_pos[0], x.y - st.bin_pos[1]))

        if ready:
            near.job_station = st.id
            near.phase = "to_bin"
            near.path = self.w.nav.find_path((near.x, near.y), st.bin_pos)
            o["_bin_t"] = self.w.time
            total = sum(st.bin_items.values())
            self.think(
                f"{o['id']} 订单箱已装 {total} 件，派 {near.id} 送 {self.w.dock['label']}",
                "dispatch",
            )
        elif st.totes or any(s.job_station == st.id for s in self.w.shuttles):
            # 货还在路上 → 先把机器人调到工位旁待命，到了就抓箱，省一个来回
            near.job_station = st.id
            near.phase = "to_stand"
            near.path = self.w.nav.find_path((near.x, near.y), st.stand_pos)
            self.think(f"{o['id']} 还有货在途，先调 {near.id} 到 {st.id} 待命", "dispatch")

    # ---------------------------------------------------------------- 快照

    def snapshot(self) -> dict:
        pending = sum(
            1 for o in self.orders for t in o["tasks"] if t["shuttle"] is None
        )

        def brief(o: dict) -> dict:
            d = {k: v for k, v in o.items() if k != "tasks" and not k.startswith("_")}
            d["allocation"] = {lane["station"]: sum(lane["req"].values()) for lane in self._lanes(o)}
            d["pending"] = sum(1 for t in o["tasks"] if t["shuttle"] is None)
            d["trips_total"] = len(o["tasks"])
            return d

        return {
            "receiving": self.receiving.snapshot(),
            "station_units": dict(self.station_units),
            "orders": [brief(o) for o in self.orders],
            "history": [brief(o) for o in self.history[-2:]],
            "log": self.log[-40:],
            "stats": self.stats,
            "queued": len(self.queue),
            "pending_tasks": pending,
            "colors": SKU_COLORS,
            "advice": self.last_advice,
            "agent": self.agent.info() if self.agent is not None else None,
        }

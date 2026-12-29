"""仓库世界：静态设施 + 运动要素 + 每帧推进。

设计要点
--------
1. 连续坐标（米），每个运动要素有独立速度：穿梭车 2.2 m/s、人形机器人 1.15 m/s。
2. 三类要素分工明确，谁也替代不了谁：
     穿梭车  跑得快、只能在通道里走、一次只驮一个货箱
     机械臂  固定在工位、速度慢（2.2 s/件）、只能覆盖手臂半径内
     人形机器人 走得慢、但能在工位和出库口之间灵活搬运订单箱
3. 每个要素是一个小状态机，只认「目标点 + 阶段 + 计时器」，
   不需要知道自己为什么被派到这里 —— 派活是 agent 的事。
"""

from __future__ import annotations

import math
import random
from dataclasses import dataclass, field
from typing import Dict, List, Optional, Tuple

from .nav import NavGrid, Point

SKU_COLORS = {
    "A": "#D85A30",
    "B": "#7F77DD",
    "C": "#639922",
    "D": "#1F8A8A",
    "E": "#B5478A",
}
SKUS = ["A", "B", "C", "D", "E"]

# 世界尺寸（米）
WORLD_W = 64.0
WORLD_H = 36.0

# 货架阵列
RACK_X0 = 15.0
RACK_Y0 = 8.0
RACK_W = 6.0
RACK_D = 1.6
RACK_PITCH_X = 9.0
RACK_PITCH_Y = 4.0
RACK_COLS = 5
RACK_ROWS = 6

# 速度（米/秒）
SHUTTLE_SPEED = 2.2
HUMANOID_SPEED = 1.15
ARM_PICK_TIME = 2.2

LOAD_TIME = 1.2
UNLOAD_TIME = 1.0
BIN_PICK_TIME = 0.9
DELIVER_TIME = 0.9

# 订单箱容量（件）。装满就得先出库一趟，人形机器人才能一直在干活
BIN_CAPACITY = 6
# 单个料箱容量（件）。一张车只驮一个料箱，所以一趟从同一个货架最多取这么多
TOTE_CAPACITY = 3


@dataclass
class Rack:
    id: str
    x: float
    y: float
    w: float
    h: float
    stock: Dict[str, int]
    port: Point
    label: str

    @property
    def cx(self) -> float:
        return self.x + self.w / 2


@dataclass
class Station:
    id: str
    x: float          # 机械臂基座
    y: float
    bays: List[Point]
    bin_pos: Point
    arm_id: str
    totes: Dict[str, int] = field(default_factory=dict)
    bin_items: Dict[str, int] = field(default_factory=dict)
    bay_owner: Dict[int, Optional[str]] = field(default_factory=dict)
    label: str = ""
    order_id: Optional[str] = None   # 本工位当前归属的订单，跨订单货物一律不许进缓存
    stand_pos: Point = (0.0, 0.0)    # 人形机器人待命位，比工位略靠下，不挡机械臂

    def free_bay(self) -> Optional[int]:
        for i in range(len(self.bays)):
            if self.bay_owner.get(i) is None:
                return i
        return None


@dataclass
class Shuttle:
    id: str
    x: float
    y: float
    speed: float = SHUTTLE_SPEED
    heading: float = 0.0
    phase: str = "idle"       # idle / to_rack / loading / to_station / unloading
    timer: float = 0.0
    path: List[Point] = field(default_factory=list)
    load: Optional[Dict[str, int]] = None
    job_rack: Optional[str] = None
    job_station: Optional[str] = None
    job_bay: int = 0
    job_qty: Dict[str, int] = field(default_factory=dict)
    job_order: Optional[str] = None
    pick_task: Optional[dict] = None
    home: Point = (13.0, 6.0)
    label: str = ""


@dataclass
class Arm:
    id: str
    x: float
    y: float
    station_id: str
    angle: float = -math.pi / 2
    target_angle: float = -math.pi / 2
    phase: str = "idle"       # idle / picking
    timer: float = 0.0
    reach: float = 3.6
    job_items: int = 0
    job_sku: Optional[str] = None
    job_from: Point = (0.0, 0.0)
    label: str = ""


@dataclass
class Humanoid:
    id: str
    x: float
    y: float
    speed: float = HUMANOID_SPEED
    heading: float = 0.0
    phase: str = "idle"       # idle / to_bin / pick_bin / to_dock / deliver / return
    timer: float = 0.0
    path: List[Point] = field(default_factory=list)
    carrying: Optional[Dict[str, int]] = None
    job_station: Optional[str] = None
    home: Point = (0.0, 0.0)
    walked: float = 0.0
    label: str = ""


class World:
    def __init__(self, seed: int = 7):
        self.time = 0.0
        self.events: List[dict] = []
        self.nav = NavGrid(WORLD_W, WORLD_H, cell=1.0, margin=0.45)
        self.racks: List[Rack] = []
        self.stations: List[Station] = []
        self.arms: List[Arm] = []
        self.shuttles: List[Shuttle] = []
        self.humanoids: List[Humanoid] = []
        self.dock = {"id": "D1", "x": 1.0, "y": 15.0, "w": 6.0, "h": 6.0, "label": "出库口"}
        self.receiving_port = (4.0, 12.5)
        self._build(seed)

    # ------------------------------------------------------------------ 构建

    def _build(self, seed: int) -> None:
        rng = random.Random(seed)

        for j in range(RACK_ROWS):
            for i in range(RACK_COLS):
                x = RACK_X0 + i * RACK_PITCH_X
                y = RACK_Y0 + j * RACK_PITCH_Y
                n_sku = rng.choice([1, 2])
                stock: Dict[str, int] = {}
                for sku in rng.sample(SKUS, n_sku):
                    stock[sku] = rng.randint(3, 6)
                rid = f"R{j * RACK_COLS + i + 1:02d}"
                self.racks.append(
                    Rack(
                        id=rid,
                        x=x,
                        y=y,
                        w=RACK_W,
                        h=RACK_D,
                        stock=stock,
                        port=(x + RACK_W / 2, y + RACK_D + 1.2),
                        label=rid,
                    )
                )
                self.nav.block_rect(x, y, RACK_W, RACK_D, pad=0.45)

        for sid, cy in (("S1", 6.0), ("S2", 29.0)):
            self.stations.append(
                Station(
                    id=sid,
                    x=7.5,
                    y=cy,
                    bays=[(10.5, cy - 1.7), (10.5, cy), (10.5, cy + 1.7)],
                    bin_pos=(9.0, cy),
                    stand_pos=(9.0, cy - 3.2),
                    arm_id=f"ARM-{sid[-1]}",
                    bay_owner={0: None, 1: None, 2: None},
                    label=f"工位 {sid}",
                )
            )
        for st in self.stations:
            self.arms.append(
                Arm(
                    id=st.arm_id,
                    x=st.x,
                    y=st.y,
                    station_id=st.id,
                    label=st.arm_id,
                )
            )

        for k, y in enumerate((6.0, 17.5, 29.0)):
            self.shuttles.append(
                Shuttle(id=f"AGV-{k + 1}", x=13.0, y=y, home=(13.0, y), label=f"AGV-{k + 1}")
            )

        for k, (x, y) in enumerate(((5.0, 11.5), (5.0, 24.5))):
            self.humanoids.append(
                Humanoid(id=f"HR-{k + 1}", x=x, y=y, home=(x, y), label=f"HR-{k + 1}")
            )

    # ------------------------------------------------------------------ 查询

    def rack(self, rid: str) -> Optional[Rack]:
        for r in self.racks:
            if r.id == rid:
                return r
        return None

    def station(self, sid: str) -> Optional[Station]:
        for s in self.stations:
            if s.id == sid:
                return s
        return None

    def arm_of(self, sid: str) -> Optional[Arm]:
        for a in self.arms:
            if a.station_id == sid:
                return a
        return None

    def shuttle(self, eid: str) -> Optional[Shuttle]:
        for s in self.shuttles:
            if s.id == eid:
                return s
        return None

    def humanoid(self, eid: str) -> Optional[Humanoid]:
        for h in self.humanoids:
            if h.id == eid:
                return h
        return None

    def racks_with(self, sku: str, min_qty: int = 1) -> List[Rack]:
        return [r for r in self.racks if r.stock.get(sku, 0) >= min_qty]

    def drain_events(self) -> List[dict]:
        ev, self.events = self.events, []
        return ev

    # ------------------------------------------------------------------ 运动

    def _advance(self, e, dt: float) -> bool:
        """沿路点前进，返回是否已到达终点。"""
        budget = e.speed * dt
        while budget > 1e-6 and e.path:
            tx, ty = e.path[0]
            dx, dy = tx - e.x, ty - e.y
            d = math.hypot(dx, dy)
            if d < 1e-6:
                e.path.pop(0)
                continue
            e.heading = math.atan2(dy, dx)
            if d <= budget:
                e.x, e.y = tx, ty
                e.path.pop(0)
                budget -= d
                if hasattr(e, "walked"):
                    e.walked += d
            else:
                e.x += dx / d * budget
                e.y += dy / d * budget
                if hasattr(e, "walked"):
                    e.walked += budget
                budget = 0.0
        return not e.path

    def _go(self, e, target: Point) -> None:
        e.path = self.nav.find_path((e.x, e.y), target)

    # ------------------------------------------------------------------ 推进

    def step(self, dt: float) -> None:
        self.time += dt
        for s in self.shuttles:
            self._step_shuttle(s, dt)
        for h in self.humanoids:
            self._step_humanoid(h, dt)
        for a in self.arms:
            self._step_arm(a, dt)

    def _step_shuttle(self, s: Shuttle, dt: float) -> None:
        if s.phase == "to_receive":
            if self._advance(s, dt):
                s.phase, s.timer = "receiving", LOAD_TIME
        elif s.phase == "receiving":
            s.timer -= dt
            if s.timer <= 0:
                s.phase = "to_store"
                s.load = dict(s.job_qty)
                self._go(s, self.rack(s.job_rack).port)
        elif s.phase == "to_store":
            if self._advance(s, dt):
                s.phase, s.timer = "storing", UNLOAD_TIME
        elif s.phase == "storing":
            s.timer -= dt
            if s.timer <= 0:
                rack = self.rack(s.job_rack)
                for sku, n in s.load.items():
                    rack.stock[sku] = rack.stock.get(sku, 0) + n
                self.events.append(dict(type="stored", rack=rack.id, order=s.job_order,
                                        by=s.id, items=dict(s.load)))
                self._reset_shuttle(s)
        elif s.phase == "to_rack":
            if self._advance(s, dt):
                s.phase = "loading"
                s.timer = LOAD_TIME
        elif s.phase == "loading":
            s.timer -= dt
            if s.timer <= 0:
                rack = self.rack(s.job_rack) if s.job_rack else None
                st = self.station(s.job_station) if s.job_station else None
                if rack is None or st is None:
                    self._reset_shuttle(s)
                    return
                s.load = dict(s.job_qty)
                if s.pick_task is not None:
                    s.pick_task["_loaded"] = True
                for sku, n in s.job_qty.items():
                    rack.stock[sku] = max(0, rack.stock.get(sku, 0) - n)
                s.phase = "to_station"
                self._go(s, st.bays[s.job_bay])
        elif s.phase == "to_station":
            if self._advance(s, dt):
                s.phase = "unloading"
                s.timer = UNLOAD_TIME
        elif s.phase == "unloading":
            s.timer -= dt
            if s.timer <= 0:
                st = self.station(s.job_station) if s.job_station else None
                if st is not None and s.load:
                    # 只有「这单正是该工位当前订单」才收货；其余一律退回货架
                    if s.job_order is not None and s.job_order == st.order_id:
                        for sku, n in s.load.items():
                            st.totes[sku] = st.totes.get(sku, 0) + n
                        self.events.append(
                            {"type": "tote_arrived", "station": st.id, "items": dict(s.load), "by": s.id}
                        )
                    else:
                        rack = self.rack(s.job_rack) if s.job_rack else None
                        if rack is not None:
                            for sku, n in s.load.items():
                                rack.stock[sku] = rack.stock.get(sku, 0) + n
                        self.events.append(
                            {"type": "tote_returned", "station": st.id, "rack": s.job_rack,
                             "items": dict(s.load), "by": s.id}
                        )
                self._reset_shuttle(s)
        elif s.phase == "parking":
            if self._advance(s, dt):
                s.phase = "idle"
                s.path = []

    def _reset_shuttle(self, s: Shuttle) -> None:
        if s.job_station:
            st = self.station(s.job_station)
            if st is not None and st.bay_owner.get(s.job_bay) == s.id:
                st.bay_owner[s.job_bay] = None
        s.load = None
        s.job_rack = None
        s.job_station = None
        s.job_qty = {}
        s.job_order = None
        s.pick_task = None
        s.phase = "idle"
        s.timer = 0.0
        s.path = []
        # 回自己的停靠位，避免几台车卸完货叠在同一格
        if math.hypot(s.x - s.home[0], s.y - s.home[1]) > 0.4:
            s.phase = "parking"
            s.path = self.nav.find_path((s.x, s.y), s.home)

    def _step_humanoid(self, h: Humanoid, dt: float) -> None:
        if h.phase == "to_stand":
            if self._advance(h, dt):
                h.phase = "stand"
                h.path = []
        elif h.phase == "stand":
            # 站在工位旁等箱，调度器一喊就能立刻抓箱
            pass
        elif h.phase == "to_bin":
            if self._advance(h, dt):
                h.phase = "pick_bin"
                h.timer = BIN_PICK_TIME
        elif h.phase == "pick_bin":
            h.timer -= dt
            if h.timer <= 0:
                st = self.station(h.job_station) if h.job_station else None
                if st is not None:
                    h.carrying = dict(st.bin_items)
                    st.bin_items = {}
                    # 注意：缓存里的货要留给下一趟，这里绝不能清空
                h.phase = "to_dock"
                self._go(h, (self.dock["x"] + self.dock["w"] / 2, self.dock["y"] + self.dock["h"] / 2))
        elif h.phase == "to_dock":
            if self._advance(h, dt):
                h.phase = "deliver"
                h.timer = DELIVER_TIME
        elif h.phase == "deliver":
            h.timer -= dt
            if h.timer <= 0:
                items = h.carrying or {}
                self.events.append(
                    {"type": "bin_delivered", "station": h.job_station, "items": items, "by": h.id}
                )
                h.carrying = None
                h.phase = "return"
                self._go(h, h.home)
        elif h.phase == "return":
            if self._advance(h, dt):
                h.phase = "idle"
                h.job_station = None

    def _step_arm(self, a: Arm, dt: float) -> None:
        st = self.station(a.station_id)
        if st is None:
            return
        if a.phase == "picking":
            a.timer -= dt
            a.target_angle = math.atan2(a.job_from[1] - a.y, a.job_from[0] - a.x)
            if a.timer <= 0:
                # 订单箱满了就不能再往里放，等人形机器人换箱
                if sum(st.bin_items.values()) >= BIN_CAPACITY:
                    a.job_items = 0
                if a.job_items > 0 and a.job_sku and st.totes.get(a.job_sku, 0) > 0:
                    st.totes[a.job_sku] -= 1
                    if st.totes[a.job_sku] <= 0:
                        st.totes.pop(a.job_sku, None)
                    st.bin_items[a.job_sku] = st.bin_items.get(a.job_sku, 0) + 1
                    a.job_items -= 1
                    a.job_from = st.bin_pos
                    self.events.append(
                        {"type": "item_picked", "station": st.id, "sku": a.job_sku, "arm": a.id}
                    )
                else:
                    a.job_items = 0
                if a.job_items > 0:
                    a.timer = ARM_PICK_TIME
                    a.job_from = st.bays[0] if st.totes else st.bin_pos
                else:
                    a.phase = "idle"
                    a.job_sku = None
        else:
            a.target_angle = -math.pi / 2
        # 关节插值
        diff = (a.target_angle - a.angle + math.pi) % (2 * math.pi) - math.pi
        a.angle += diff * min(1.0, dt * 7.0)

    # ------------------------------------------------------------------ 快照

    def snapshot(self) -> dict:
        def mover_state(e) -> str:
            if e.phase in ("to_rack", "to_station", "to_bin", "to_dock", "return", "parking", "to_stand", "to_receive", "to_store"):
                return "moving"
            if e.phase in ("loading", "unloading", "pick_bin", "deliver", "receiving", "storing"):
                return "working"
            return "idle"

        return {
            "time": round(self.time, 2),
            "world": {"w": WORLD_W, "h": WORLD_H},
            "bin_capacity": BIN_CAPACITY,
            "dock": dict(self.dock),
            "receiving_port": self.receiving_port,
            "racks": [
                {
                    "id": r.id,
                    "x": r.x, "y": r.y, "w": r.w, "h": r.h,
                    "port": list(r.port),
                    "stock": dict(r.stock),
                }
                for r in self.racks
            ],
            "stations": [
                {
                    "id": s.id,
                    "x": s.x, "y": s.y,
                    "label": s.label,
                    "bays": [list(b) for b in s.bays],
                    "bin": list(s.bin_pos),
                    "stand": list(s.stand_pos),
                    "totes": dict(s.totes),
                    "bin_items": dict(s.bin_items),
                    "order": s.order_id,
                }
                for s in self.stations
            ],
            "arms": [
                {
                    "id": a.id,
                    "x": a.x, "y": a.y,
                    "angle": round(a.angle, 3),
                    "reach": a.reach,
                    "phase": a.phase,
                    "station": a.station_id,
                    "from": list(a.job_from),
                }
                for a in self.arms
            ],
            "shuttles": [
                {
                    "id": s.id,
                    "x": round(s.x, 3), "y": round(s.y, 3),
                    "heading": round(s.heading, 3),
                    "phase": s.phase,
                    "job_station": s.job_station,
                    "job_rack": s.job_rack,
                    "job_order": s.job_order,
                    "state": mover_state(s),
                    "load": dict(s.load) if s.load else None,
                    "path": [list(p) for p in s.path],
                }
                for s in self.shuttles
            ],
            "humanoids": [
                {
                    "id": h.id,
                    "x": round(h.x, 3), "y": round(h.y, 3),
                    "heading": round(h.heading, 3),
                    "phase": h.phase,
                    "state": mover_state(h),
                    "carrying": dict(h.carrying) if h.carrying else None,
                    "job_station": h.job_station,
                    "walked": round(h.walked, 2),
                    "path": [list(p) for p in h.path],
                }
                for h in self.humanoids
            ],
            "colors": SKU_COLORS,
        }

"""栅格导航：A* 寻路 + 路径平滑。

仓库是连续坐标，但寻路先落到 1 米栅格上跑 A*（曼哈顿下界），
再做视线平滑把折线拉直 —— 车看着才不会一格一格地拐。

A* 部分的约定和课程里讲的一致：g 是已走距离，h 是忽略障碍的曼哈顿下界，
h 可采纳，所以出来的路径一定最短。
"""

from __future__ import annotations

import heapq
import math
from typing import List, Optional, Sequence, Tuple

Point = Tuple[float, float]
Cell = Tuple[int, int]

SQRT2 = math.sqrt(2.0)


class NavGrid:
    def __init__(self, width: float, height: float, cell: float = 1.0, margin: float = 0.45):
        self.width = width
        self.height = height
        self.cell = cell
        self.cols = int(math.ceil(width / cell))
        self.rows = int(math.ceil(height / cell))
        self.blocked = [[False] * self.cols for _ in range(self.rows)]
        self._block_border(margin)

    # ---------- 栅格构建 ----------

    def _range(self, lo: float, hi: float, n: int) -> range:
        c0 = max(0, int(math.floor(lo / self.cell)))
        c1 = min(n - 1, int(math.floor(hi / self.cell)))
        return range(c0, c1 + 1)

    def block_rect(self, x: float, y: float, w: float, h: float, pad: float = 0.0) -> None:
        for r in self._range(y - pad, y + h + pad, self.rows):
            cy = (r + 0.5) * self.cell
            if not (y - pad <= cy <= y + h + pad):
                continue
            row = self.blocked[r]
            for c in self._range(x - pad, x + w + pad, self.cols):
                cx = (c + 0.5) * self.cell
                if x - pad <= cx <= x + w + pad:
                    row[c] = True

    def _block_border(self, margin: float) -> None:
        for r in range(self.rows):
            cy = (r + 0.5) * self.cell
            for c in range(self.cols):
                cx = (c + 0.5) * self.cell
                if cx < margin or cy < margin or cx > self.width - margin or cy > self.height - margin:
                    self.blocked[r][c] = True

    # ---------- 坐标换算 ----------

    def to_cell(self, p: Point) -> Cell:
        return (
            min(self.cols - 1, max(0, int(p[0] / self.cell))),
            min(self.rows - 1, max(0, int(p[1] / self.cell))),
        )

    def center(self, c: Cell) -> Point:
        return ((c[0] + 0.5) * self.cell, (c[1] + 0.5) * self.cell)

    def is_free(self, x: float, y: float) -> bool:
        c = self.to_cell((x, y))
        return not self.blocked[c[1]][c[0]]

    def nearest_free(self, p: Point, radius: int = 8) -> Optional[Cell]:
        c0 = self.to_cell(p)
        if not self.blocked[c0[1]][c0[0]]:
            return c0
        best, best_d = None, 1e9
        for r in range(c0[1] - radius, c0[1] + radius + 1):
            for c in range(c0[0] - radius, c0[0] + radius + 1):
                if 0 <= r < self.rows and 0 <= c < self.cols and not self.blocked[r][c]:
                    d = (c - c0[0]) ** 2 + (r - c0[1]) ** 2
                    if d < best_d:
                        best, best_d = (c, r), d
        return best

    # ---------- A* ----------

    def astar(self, start: Cell, goal: Cell) -> Optional[List[Cell]]:
        if self.blocked[start[1]][start[0]] or self.blocked[goal[1]][goal[0]]:
            return None

        def h(c: Cell) -> float:
            return abs(c[0] - goal[0]) + abs(c[1] - goal[1])

        open_heap: List[Tuple[float, int, Cell]] = [(h(start), 0, start)]
        came: dict = {}
        g_best = {start: 0.0}
        closed = set()
        seq = 1

        while open_heap:
            _, _, cur = heapq.heappop(open_heap)
            if cur in closed:
                continue
            if cur == goal:
                path = [cur]
                while cur in came:
                    cur = came[cur]
                    path.append(cur)
                path.reverse()
                return path
            closed.add(cur)
            for dx, dy in ((1, 0), (-1, 0), (0, 1), (0, -1), (1, 1), (1, -1), (-1, 1), (-1, -1)):
                nc = (cur[0] + dx, cur[1] + dy)
                if not (0 <= nc[0] < self.cols and 0 <= nc[1] < self.rows):
                    continue
                if self.blocked[nc[1]][nc[0]]:
                    continue
                diag = dx != 0 and dy != 0
                if diag:
                    # 不许贴着货架角斜穿
                    if self.blocked[cur[1]][nc[0]] or self.blocked[nc[1]][cur[0]]:
                        continue
                step = SQRT2 if diag else 1.0
                g = g_best[cur] + step
                if g < g_best.get(nc, 1e9):
                    g_best[nc] = g
                    came[nc] = cur
                    heapq.heappush(open_heap, (g + h(nc), seq, nc))
                    seq += 1
        return None

    # ---------- 路径 ----------

    def line_free(self, a: Point, b: Point, step: float = 0.2) -> bool:
        dist = math.hypot(b[0] - a[0], b[1] - a[1])
        n = max(1, int(dist / step))
        for i in range(n + 1):
            t = i / n
            if not self.is_free(a[0] + (b[0] - a[0]) * t, a[1] + (b[1] - a[1]) * t):
                return False
        return True

    def find_path(self, start: Point, goal: Point) -> List[Point]:
        """返回世界坐标路点序列（含首尾）。走不通就退化成直连，由调用方兜底。"""
        s = self.nearest_free(start)
        g = self.nearest_free(goal)
        if s is None or g is None:
            return [tuple(start), tuple(goal)]
        cells = self.astar(s, g)
        if not cells:
            return [tuple(start), tuple(goal)]

        pts: List[Point] = [self.center(c) for c in cells]
        pts[0] = tuple(start)
        pts[-1] = tuple(goal)
        return self.smooth(pts)

    def smooth(self, pts: Sequence[Point]) -> List[Point]:
        if len(pts) <= 2:
            return list(pts)
        out: List[Point] = [pts[0]]
        i = 0
        while i < len(pts) - 1:
            j = len(pts) - 1
            while j > i + 1 and not self.line_free(pts[i], pts[j]):
                j -= 1
            out.append(pts[j])
            i = j
        return out

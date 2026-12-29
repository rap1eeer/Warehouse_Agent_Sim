"""网页工具目录、授权、参数校验与审计。网页订单提交至正在显示的仿真。"""
from __future__ import annotations

import re
import hashlib
import secrets
import threading
import time
from collections import Counter, deque
from copy import deepcopy
from dataclasses import replace

from agent.orchestrator import CN_NUM
from agent.inventory import stock_report, require_stock
from agent.tools import (Tool, ToolError, canonical_order, fields, parse_call, receipt,
                         validate, warehouse_registry)
from sim.world import SKUS

ROLES = ("viewer", "dispatcher")
NUM = r"([0-9]{1,3}|[一二两三四五六七八九十])"
SKU = r"SKU\s*[-_]?\s*([A-E])"


def parse_order(text):
    """完整匹配每个商品片段，不从非法句子中截取合法子串。"""
    if type(text) is not str or not 1 <= len(text) <= 256:
        raise ToolError("INVALID_COMMAND", "请输入 1 至 256 个字符的订单。")
    line = re.sub(r"^(?:请)?(?:尽快)?(?:取出|取|出库)?\s*", "", text.strip().upper())
    line = re.sub(r"\s*(?:送到出库口|送至出库口)?[。！!]?$", "", line)
    items = {}
    for part in re.split(r"\s*(?:和|及|、|，|,|\+)\s*", line):
        normal = re.fullmatch(NUM + r"\s*(?:件|个|箱)?\s*的?\s*" + SKU, part)
        reverse = re.fullmatch(SKU + r"\s*(?:[×X*]|乘以)\s*" + NUM, part)
        if normal:
            raw, sku = normal.groups()
        elif reverse:
            sku, raw = reverse.groups()
        else:
            raise ToolError("INVALID_COMMAND", "请按“取 2 件 SKU-A 和 1 件 SKU-B”输入，仅支持 A 至 E。")
        qty = int(raw) if raw.isdigit() else CN_NUM[raw]
        if qty < 1:
            raise ToolError("INVALID_ARGUMENT", "每种商品的数量必须为正整数。")
        items[sku] = items.get(sku, 0) + qty
    return items


def live_order(orch, args, deadline):
    result = orch.submit(canonical_order(args["items"]))
    if not result["ok"]:
        raise ToolError("ORDER_REJECTED", result["error"], 409)
    if result.get("queued"):
        return {"status": "queued", "position": result["position"]}
    return receipt(result["order"])


def lookup(orch, args, deadline):
    for order in orch.orders + orch.history:
        if order["id"] == args["order_id"]:
            return receipt(order)
    raise ToolError("ORDER_NOT_FOUND", "未找到该编号，请检查当前和最近六笔订单。", 404)


def stock_totals(orch, args, deadline):
    return {k: sum(r.stock.get(k, 0) for r in orch.w.racks) for k in SKUS}


def fleet(orch, args, deadline):
    return {unit.id: unit.phase for unit in orch.w.shuttles + orch.w.arms + orch.w.humanoids}


def progress(orch, args, deadline):
    return {"running": len(orch.orders), "queued": len(orch.queue), **orch.stats}


TEMPLATES = {
    "inventory.summary": ("全仓库存汇总", stock_totals),
    "fleet.status": ("设备状态查询", fleet),
    "order.stats": ("订单统计查询", progress),
}
TITLES = {"inventory.query": "单品库存查询", "order.get": "订单进度查询",
          "order.ship": "提交出库订单", "stock.receive": "提交入库单"}
SAMPLES = {"inventory.query": {"sku": "A"}, "order.get": {"order_id": "#001"},
           "order.ship": {"items": {"A": 2, "B": 1}}, "stock.receive": {"items": {"E": 6}}}


def receive(orch, args, deadline):
    return orch.receiving.submit(orch, args["items"])


def exact(data, keys):
    if type(data) is not dict or set(data) != set(keys):
        raise ToolError("INVALID_REQUEST", "请求字段与接口要求不符。")


class Console:
    def __init__(self, engine, code=None):
        self.engine = engine
        self.code = code or secrets.token_hex(8)
        self.classroom = False
        self._verified = None
        self.registry = warehouse_registry()
        schema = self.registry.resolve("order.ship", "dispatcher").parameters
        self.registry.register(Tool("stock.receive", "将到货交给穿梭车，完成上架后计入库存。每单最多 30 件。",
                                    deepcopy(schema), ("dispatcher",), receive, writes=True))
        for tool in self.registry.catalog():
            if tool.name == "order.ship":
                self.registry.update(tool.name, replace(tool, execute=live_order,
                    description="提交到当前动画仓库。A 至 E，单项为正整数，总量不超过 30 件。"))
            if tool.name == "order.get":
                self.registry.update(tool.name, replace(tool, execute=lookup,
                    description="按订单编号查询执行中或最近六笔已结束的订单。"))
        self.lock = threading.RLock()
        self.testing = threading.Lock()
        self.counts = Counter()
        self.logs = deque(maxlen=120)
        self.receipts = {}
        self.last_test = []
        self.control = None

    def identity(self, headers):
        auth = headers.get_all("Authorization", [])
        if not auth:
            return "viewer"
        if len(auth) == 1 and auth[0].isascii() and auth[0].startswith("Bearer "):
            token = auth[0][7:]
            if self.classroom:
                # 本机课堂版只存校验值。定时刷新使用已验证摘要，避免每秒重复派生。
                fingerprint = hashlib.sha256(token.encode()).digest()
                if self._verified and secrets.compare_digest(self._verified, fingerprint):
                    return "dispatcher"
                check = hashlib.pbkdf2_hmac("sha256", token.encode(),
                                            bytes.fromhex("e11e84ad839d3c68c16e4c746566f697"), 300000)
                if secrets.compare_digest(check, bytes.fromhex("44aa69ff62a6008589f19e9954cabcb2422eecf11b4d7d6fb7f6b36c9e0bec89")):
                    self._verified = fingerprint
                    return "dispatcher"
            elif secrets.compare_digest(token, self.code):
                return "dispatcher"
        raise ToolError("UNAUTHORIZED", "管理码无效，请核对当前服务启动时的管理码。", 401)

    def record(self, role, name, outcome, code, message, kind="call"):
        with self.lock:
            if kind == "call":
                self.counts[outcome] += 1
            self.logs.appendleft(dict(time=time.strftime("%H:%M:%S"), role=role, tool=name,
                                      outcome=outcome, code=code, message=message, kind=kind))

    def snapshot(self, role):
        with self.lock:
            tools = [dict(name=t.name, title=TITLES.get(t.name, t.description),
                          description=t.description, enabled=t.enabled, roles=t.roles,
                          parameters=t.parameters, sample=SAMPLES.get(t.name, {}),
                          custom=t.name not in TITLES, writes=t.writes)
                     for t in self.registry.catalog()]
            return dict(ok=True, role=role, tools=tools, counts=dict(self.counts),
                        logs=list(self.logs), tests=self.last_test, control=self.control,
                        templates={k: v[0] for k, v in TEMPLATES.items()})

    def inventory(self, role):
        with self.lock:
            if role != "dispatcher":
                raise ToolError("FORBIDDEN", "库存统计仅对调度员开放。", 403)
            self.registry.resolve("inventory.query", role)
            with self.engine.lock:
                report = stock_report(self.engine.orch)
                report["paused"] = self.engine.paused
                return report

    def manage(self, data):
        with self.lock:
            if type(data) is not dict or type(data.get("name")) is not str:
                raise ToolError("INVALID_REQUEST", "需要有效工具名。")
            name = data["name"]
            action = data.get("action")
            current = {t.name: t for t in self.registry.catalog()}
            if action == "register":
                exact(data, ("name", "action", "template"))
                if not re.fullmatch(r"[a-z][a-z0-9_]*(?:\.[a-z][a-z0-9_]*)+", name) or len(name) > 48:
                    raise ToolError("INVALID_NAME", "请输入小写英文分段名称，例如 stock.total。")
                if name in current or len(current) >= 20:
                    raise ToolError("CONFLICT", "名称已注册或工具总数达到 20。", 409)
                if type(data["template"]) is not str or data["template"] not in TEMPLATES:
                    raise ToolError("INVALID_TEMPLATE", "请选择内置查询模板。")
                title, execute = TEMPLATES[data["template"]]
                self.registry.register(Tool(name, title, fields(), ("dispatcher",), execute))
                note = "注册成功，默认仅调度员可调用。"
            elif name not in current:
                raise ToolError("UNKNOWN_TOOL", "工具不存在。", 404)
            elif action == "remove":
                exact(data, ("name", "action"))
                if name in TITLES:
                    raise ToolError("PROTECTED", "内置工具仅可停用。", 403)
                self.registry.update(name, None)
                note = "已移除自定义工具。"
            elif action == "configure":
                exact(data, ("name", "action", "enabled", "roles"))
                roles = data["roles"]
                if (type(data["enabled"]) is not bool or type(roles) is not list
                        or any(r not in ROLES for r in roles) or len(set(roles)) != len(roles)):
                    raise ToolError("INVALID_ARGUMENT", "请检查启用状态和角色。")
                if current[name].writes and "viewer" in roles:
                    raise ToolError("READ_ONLY", "普通用户为只读身份，不能授予出入库权限。", 403)
                self.registry.update(name, replace(current[name], enabled=data["enabled"], roles=tuple(roles)))
                allowed = "、".join("普通用户" if r == "viewer" else "调度员" for r in roles)
                note = ("已启用" if data["enabled"] else "已停用") + (
                    "，已授权给" + allowed if roles else "，未向任何身份授权。")
            else:
                raise ToolError("INVALID_REQUEST", "未知管理动作。")
            self.record("dispatcher", name, "success", action, note, "policy")
            return {"ok": True, "message": note}

    def call(self, role, data, command=False, preview=False):
        with self.lock:
            if command:
                self.registry.resolve("order.ship", role)
                if type(data) is not dict or set(data) not in ({"text"}, {"text", "request_id"}):
                    raise ToolError("INVALID_REQUEST", "订单只能包含 text 和可选的 request_id。")
                data = {"request_id": data.get("request_id", secrets.token_hex(10)),
                        "tool": "order.ship", "arguments": {"items": parse_order(data["text"])}}
            rid, name, args = parse_call(data)
            tool = self.registry.resolve(name, role)
            validate(args, tool.parameters)
            if name == "stock.receive" and sum(args["items"].values()) > 30:
                raise ToolError("LIMIT_EXCEEDED", "单次入库总量不能超过 30 件。")
            if name == "order.ship":
                canonical_order(args["items"])
            key = (role, rid)
            if tool.writes and not preview and key in self.receipts:
                previous, response = self.receipts[key]
                if previous != data:
                    raise ToolError("ID_CONFLICT", "请求编号已用于其他参数。", 409)
                self.record(role, name, "replayed", "REPLAY", "已复用接单回执。")
                return {**response, "replayed": True}
            if not self.engine.lock.acquire(timeout=3):
                raise ToolError("TIMEOUT", "等待仓库超时，未提交。", 504)
            try:
                if name == "order.ship":
                    require_stock(self.engine.orch, args["items"])
                if preview:
                    self.record(role, name, "success", "VALID", "参数与权限检查通过，未执行。", "check")
                    return dict(ok=True, result={"message": "校验通过，未执行工具。"})
                result = tool.execute(self.engine.orch, args, None)
            finally:
                self.engine.lock.release()
            response = dict(ok=True, request_id=rid, tool=name, replayed=False, result=result)
            if tool.writes:
                self.receipts[key] = (data, response)
            self.record(role, name, "success", "OK", "订单已受理。" if tool.writes else "查询成功。")
            return response

    def run_tests(self):
        if not self.testing.acquire(blocking=False):
            raise ToolError("BUSY", "测试正在运行。", 409)
        try:
            from server.console_checks import exercise
            with self.lock:
                registry = deepcopy(self.registry)
            rows, control = exercise(registry)
            with self.lock:
                self.last_test = rows
                self.control = control
                for row in rows:
                    self.record(row["role"], row["number"], "blocked" if row["passed"] else "failed",
                                row["actual"], row["label"], "test")
            return dict(ok=True, tests=rows, control=control)
        finally:
            self.testing.release()

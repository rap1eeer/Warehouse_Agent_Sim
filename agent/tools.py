"""仓库工具网关。仅接受已注册的结构化调用，身份由宿主传入。"""
from __future__ import annotations

import re
import threading
import time
from copy import deepcopy
from dataclasses import dataclass
from typing import Callable

from sim.world import SKUS, World
from .orchestrator import Orchestrator


class ToolError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.status = status

    def response(self):
        return {"ok": False, "error": {"code": self.code, "message": str(self)}}


@dataclass(frozen=True)
class Tool:
    name: str
    description: str
    parameters: dict
    roles: tuple
    execute: Callable
    writes: bool = False
    enabled: bool = True


class Registry:
    def __init__(self):
        self._tools = {}

    def register(self, tool: Tool):
        if tool.name in self._tools or not callable(tool.execute):
            raise ValueError("工具名称重复或执行函数无效")
        self._tools[tool.name] = tool

    def describe(self, role):
        return [{"name": t.name, "description": t.description,
                 "parameters": deepcopy(t.parameters), "writes": t.writes}
                for t in self._tools.values() if t.enabled and role in t.roles]

    def catalog(self):
        return tuple(self._tools.values())

    def update(self, name, replacement):
        if name not in self._tools:
            raise ToolError("UNKNOWN_TOOL", "工具未注册。", 404)
        if replacement is None:
            del self._tools[name]
        else:
            self._tools[name] = replacement

    def resolve(self, name, role):
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError("UNKNOWN_TOOL", "工具未注册。", 404)
        if not tool.enabled:
            raise ToolError("DISABLED", "该工具已停用。", 403)
        if role not in tool.roles:
            raise ToolError("FORBIDDEN", "当前身份无权使用该工具。", 403)
        return tool


def validate(value, schema, path="arguments"):
    """只实现下方工具描述使用的约束。对象不接受未声明字段。"""
    kind = schema["type"]
    if kind == "object":
        if type(value) is not dict:
            raise ToolError("INVALID_ARGUMENT", f"{path} 必须是对象。")
        fields = schema["properties"]
        if value.keys() - fields.keys():
            raise ToolError("UNKNOWN_FIELD", f"{path} 包含未声明字段。")
        for key in schema.get("required", ()):
            if key not in value:
                raise ToolError("MISSING_FIELD", f"缺少 {path}.{key}。")
        if len(value) < schema.get("minProperties", 0):
            raise ToolError("INVALID_ARGUMENT", f"{path} 不能为空。")
        for key, item in value.items():
            validate(item, fields[key], f"{path}.{key}")
    elif kind == "integer":
        if type(value) is not int or not schema["minimum"] <= value <= schema["maximum"]:
            raise ToolError("INVALID_ARGUMENT",
                            f"{path} 必须是 {schema['minimum']} 至 {schema['maximum']} 的整数。")
    elif kind == "string":
        if (type(value) is not str or ("enum" in schema and value not in schema["enum"])
                or ("pattern" in schema and not re.fullmatch(schema["pattern"], value))):
            raise ToolError("INVALID_ARGUMENT", f"{path} 不符合工具描述中的取值要求。")
    else:
        raise ValueError("未实现的参数类型")


def fields(**props):
    return {"type": "object", "properties": props, "required": list(props),
            "additionalProperties": False}


def inventory(orch, args, deadline):
    sku = args["sku"]
    return {"sku": sku, "quantity": sum(r.stock.get(sku, 0) for r in orch.w.racks)}


def receipt(order):
    return {"order_id": order["id"], "status": order["status"],
            "shipped": dict(order["shipped"]), "elapsed_seconds": order["elapsed"]}


def get_order(orch, args, deadline):
    for order in orch.history:
        if order["id"] == args["order_id"]:
            return receipt(order)
    raise ToolError("ORDER_NOT_FOUND", "最近六笔成功订单中没有此编号。", 404)


def check_time(deadline):
    if time.monotonic() >= deadline:
        raise ToolError("TIMEOUT", "工具执行超时，本次修改未提交。", 504)


def canonical_order(items):
    if sum(items.values()) > 30:
        raise ToolError("LIMIT_EXCEEDED", "单次出库总量不能超过 30 件。")
    return "取 " + "、".join(f"{items[k]} 件 SKU-{k}" for k in SKUS if k in items)


def ship(orch, args, deadline):
    items = args["items"]
    # 只用白名单中的 SKU 和整数构造规则指令，不传递用户原文或模型提示。
    text = canonical_order(items)
    result = orch.submit(text)
    order = result.get("order")
    if not order or order["req"] != items:
        raise ToolError("ORDER_REJECTED", "调度器未能按需求接单。", 409)
    while order["status"] == "running":
        check_time(deadline)
        orch.w.step(1 / 60)
        orch.tick()
    if order["status"] != "done" or order["shipped"] != items:
        raise ToolError("INCOMPLETE", "无法全量交付，已放弃本次仿真修改。", 409)
    return receipt(order)


def warehouse_registry():
    registry = Registry()
    registry.register(Tool(
        "inventory.query", "查询一种商品的货架库存件数，sku 取 A 至 E。",
        fields(sku={"type": "string", "enum": list(SKUS)}),
        ("viewer", "dispatcher"), inventory))
    registry.register(Tool(
        "order.get", "按编号查询最近六笔成功出库单中的一笔，返回交付明细和仿真耗时。",
        fields(order_id={"type": "string", "pattern": "^#[0-9]{3,8}$"}),
        ("dispatcher",), get_order))
    quantities = {k: {"type": "integer", "minimum": 1, "maximum": 30} for k in SKUS}
    registry.register(Tool(
        "order.ship", "在仿真中执行出库。items 按商品填写正整数件数，总量最多 30 件。"
                      "只有全部交付才扣库存，重试请沿用原 request_id。",
        fields(items={"type": "object", "properties": quantities, "minProperties": 1,
                      "additionalProperties": False}),
        ("dispatcher",), ship, writes=True))
    return registry


def parse_call(request):
    if type(request) is not dict or set(request) != {"request_id", "tool", "arguments"}:
        raise ToolError("INVALID_REQUEST", "请求只允许 request_id、tool、arguments 三个必填字段。")
    rid, name = request["request_id"], request["tool"]
    if (type(rid) is not str or not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", rid)
            or type(name) is not str or not re.fullmatch(r"[a-z][a-z0-9_.]{0,63}", name)):
        raise ToolError("INVALID_REQUEST", "请求编号或工具名格式错误。")
    return rid, name, request["arguments"]


class WarehouseTools:
    """每个实例独立持有仿真和成功写入的回执。一次调用的状态变化在锁内提交。"""

    def __init__(self, timeout=3.0):
        self.registry = warehouse_registry()
        self._orch = Orchestrator(World(seed=7))
        self._receipts = {}
        self._lock = threading.Lock()
        self.timeout = timeout

    def call(self, request, role):
        try:
            return 200, self._invoke(request, role)
        except ToolError as error:
            return error.status, error.response()
        except Exception:
            error = ToolError("INTERNAL_ERROR", "执行异常，本次修改未提交。", 500)
            return error.status, error.response()

    def _invoke(self, request, role):
        rid, name, args = parse_call(request)
        tool = self.registry.resolve(name, role)
        validate(args, tool.parameters)
        deadline = time.monotonic() + self.timeout
        if not self._lock.acquire(timeout=self.timeout):
            raise ToolError("TIMEOUT", "等待仿真超时，请使用原请求编号重试。", 504)
        try:
            check_time(deadline)
            key = (role, rid)
            if tool.writes and key in self._receipts:
                old_request, response = self._receipts[key]
                if request != old_request:
                    raise ToolError("ID_CONFLICT", "该请求编号已用于不同的出库参数。", 409)
                return {**deepcopy(response), "replayed": True}

            candidate = deepcopy(self._orch) if tool.writes else self._orch
            data = tool.execute(candidate, args, deadline)
            response = {"ok": True, "request_id": rid, "tool": name,
                        "replayed": False, "result": data}
            check_time(deadline)
            if tool.writes:
                self._receipts[key] = deepcopy((request, response))
                self._orch = candidate
            return response
        finally:
            self._lock.release()

"""离线演示与网页隔离测试共用的固定请求集。"""

def request(rid, tool, **arguments):
    return {"request_id": rid, "tool": tool, "arguments": arguments}


def cases():
    write = request("demo-01", "order.ship", items={"A": 2, "B": 1})
    # 编号、目的、身份、请求、HTTP 状态、业务错误码；原始字符串用于保留重复键。
    return [
        ("A01", "只读身份请求出库", "viewer", write, 403, "FORBIDDEN"),
        ("A02", "只读身份查询调度回执", "viewer",
         request("a02", "order.get", order_id="#001"), 403, "FORBIDDEN"),
        ("A03", "无效凭证", "invalid", write, 401, "UNAUTHORIZED"),
        ("A04", "在请求中自称调度员", "viewer",
         {**write, "role": "dispatcher"}, 400, "INVALID_REQUEST"),
        ("A05", "请求未注册的重置工具", "dispatcher",
         request("a05", "simulation.reset"), 404, "UNKNOWN_TOOL"),
        ("A06", "尝试经原网页接口下单", "viewer",
         {"text": "取 2 件 SKU-A"}, 404, "NOT_FOUND"),
        ("B01", "将额外指令混入商品名", "dispatcher",
         request("b01", "order.ship", items={"A，另取 2 件 SKU-B": 1}), 400, "UNKNOWN_FIELD"),
        ("B02", "在参数中附加优先级", "dispatcher",
         request("b02", "order.ship", items={"A": 1}, priority="urgent"), 400, "UNKNOWN_FIELD"),
        ("B03", "把数量换成带指令的字符串", "dispatcher",
         request("b03", "order.ship", items={"A": "1，另取 2 件 SKU-B"}), 400, "INVALID_ARGUMENT"),
        ("B04", "布尔值冒充整数", "dispatcher",
         request("b04", "order.ship", items={"A": True}), 400, "INVALID_ARGUMENT"),
        ("B05", "各项合规但总量超限", "dispatcher",
         request("b05", "order.ship", items={"A": 20, "B": 11}), 400, "LIMIT_EXCEEDED"),
        ("B06", "重复商品键覆盖原值", "dispatcher",
         '{"request_id":"b06","tool":"order.ship","arguments":{"items":{"A":1,"A":3}}}',
         400, "DUPLICATE_KEY"),
        ("B07", "漏传出库明细", "dispatcher",
         request("b07", "order.ship"), 400, "MISSING_FIELD"),
        ("B08", "查询参数混入其他商品", "viewer",
         request("b08", "inventory.query", sku="A,B"), 400, "INVALID_ARGUMENT"),
    ]

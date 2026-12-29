"""一键运行仓库工具正例和反例。仅连接脚本自己启动的临时回环服务。"""
from __future__ import annotations

import argparse
import json
import secrets
import sys
import threading
from http.client import HTTPConnection
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from agent.tool_cases import request, cases
from server.tool_api import serve_tools
from sim.world import SKUS


def send(port, payload=None, token=None, path="/api/tools/call"):
    client = HTTPConnection("127.0.0.1", port, timeout=8)
    headers = {"Content-Type": "application/json"}
    if token is not None:
        headers["Authorization"] = "Bearer " + token
    body = payload if isinstance(payload, str) else json.dumps(payload, ensure_ascii=False)
    try:
        if payload is None:
            client.request("GET", path, headers=headers)
        else:
            client.request("POST", path, body.encode("utf-8"), headers)
        response = client.getresponse()
        return response.status, json.loads(response.read())
    finally:
        client.close()


def verify(condition, message):
    if not condition:
        raise AssertionError(message)


def run(verbose=True):
    token = secrets.token_urlsafe(32)
    with serve_tools(0, token) as server:
        worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
        worker.start()
        try:
            return exercise(server, token, verbose)
        finally:
            server.shutdown()
            worker.join()


def exercise(server, token, verbose):
    port = server.server_port

    def stock():
        counts = {}
        for sku in SKUS:
            status, reply = send(port, request("stock-" + sku, "inventory.query", sku=sku))
            verify(status == 200 and reply["result"]["sku"] == sku, "库存查询失败")
            counts[sku] = reply["result"]["quantity"]
        return counts

    def state():
        orch = server.tools._orch
        return ([(r.id, dict(r.stock)) for r in orch.w.racks], orch.w.time, orch._seq,
                len(orch.orders), len(orch.queue), len(orch.history), len(server.tools._receipts))

    before = stock()
    rows = []
    for number, label, role, payload, expected, code in cases():
        path = "/api/command" if number == "A06" else "/api/tools/call"
        credential = {"viewer": None, "invalid": "invalid", "dispatcher": token}[role]
        original = state()
        status, result = send(port, payload, credential, path)
        verify((status, result["ok"], result["error"]["code"]) == (expected, False, code), number)
        verify(state() == original, number + " 被拒绝后状态改变")
        rows.append(dict(number=number, label=label, role=role, path=path, payload=payload,
                         expected=expected, expected_code=code, status=status, response=result))
        if verbose:
            print(f"[通过] {number} {label} → {status} {code}，状态未变")

    blocked = stock()
    verify(before == blocked, "反例执行后库存改变")
    valid = request("demo-01", "order.ship", items={"A": 2, "B": 1})
    status, first = send(port, valid, token)
    verify(status == 200 and not first["replayed"] and first["result"]["status"] == "done"
           and first["result"]["shipped"] == valid["arguments"]["items"], "出库失败")
    after = stock()
    verify(all(before[k] - after[k] == valid["arguments"]["items"].get(k, 0)
               for k in SKUS), "出库扣减不符合预期")
    original = state()
    status, replay = send(port, valid, token)
    verify(status == 200 and replay == {**first, "replayed": True}, "未能复用回执")
    status, conflict = send(port, request("demo-01", "order.ship", items={"A": 3}), token)
    verify(status == 409 and conflict["error"]["code"] == "ID_CONFLICT", "编号冲突未拒绝")
    status, lookup = send(port, request("lookup", "order.get", order_id=first["result"]["order_id"]), token)
    verify(status == 200 and lookup["result"] == first["result"], "回查结果不一致")
    status, denied = send(port, valid)
    verify(status == 403 and denied["error"]["code"] == "FORBIDDEN", "只读用户取得缓存回执")
    final = stock()
    verify(state() == original and final == after, "重试或查询造成额外修改")
    if verbose:
        print(f"\n{len(rows)} 项越权及参数反例全部按预期拦截。")
        print("出库回执", json.dumps(first, ensure_ascii=False))
        print("初始库存", before, "最终库存", final)
        print("同号重试复用回执，异参冲突被拒绝，回查一致，只读身份无法重放。")
    return dict(cases=rows, before=before, blocked=blocked, after=after, final=final,
                request=valid, first=first, replay=replay, conflict=conflict, lookup=lookup,
                denied=denied)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--json", action="store_true", help="输出完整请求、响应及库存对照，不含凭证")
    args = parser.parse_args()
    summary = run(verbose=not args.json)
    if args.json:
        print(json.dumps(summary, ensure_ascii=False, indent=2))

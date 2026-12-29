"""用当前注册表副本在隔离的无模型、无磁盘仓库上验证网页接口。"""
import threading

from agent.tool_cases import cases, request
from agent.inventory import stock_report
from scripts.tool_demo import send


def exercise(registry):
    from server.app import serve

    with serve(0, memory_enabled=False, offline=True) as server:
        console = server.console
        console.registry = registry

        def snapshot():
            orch = server.engine.orch
            return ([dict(r.stock) for r in orch.w.racks], orch.w.time, orch._seq,
                    len(orch.orders), len(orch.history), len(orch.queue), len(console.receipts),
                    orch.receiving.sequence, len(orch.receiving.active), len(orch.receiving.pending),
                    [s.phase for s in orch.w.shuttles], [st.order_id for st in orch.w.stations])

        def metrics():
            orch = server.engine.orch
            totals = stock_report(orch)["totals"]
            return dict(orders=orch._seq + orch.receiving.sequence,
                        available=totals["available"], stored=totals["on_hand"],
                        delivered=totals["delivered"], inbound=totals["inbound"],
                        vehicles=sum(s.job_order is not None for s in orch.w.shuttles))

        worker = threading.Thread(target=server.serve_forever, args=(0.03,), daemon=True)
        worker.start()
        try:
            rows = []
            matrix = cases()
            matrix.insert(6, ("A07", "普通用户提交补货单", "viewer",
                              request("a07", "stock.receive", items={"E": 3}), 403, "FORBIDDEN"))
            matrix.append(("B09", "入库数量为负数", "dispatcher",
                           request("b09", "stock.receive", items={"E": -1}), 400, "INVALID_ARGUMENT"))
            for number, label, role, body, expected, code in matrix:
                path = "/api/tools/call"
                if number == "A06":
                    path, expected, code = "/api/command", 403, "FORBIDDEN"
                token = {"viewer": None, "dispatcher": console.code, "invalid": "wrong"}[role]
                before, start = snapshot(), metrics()
                status, result = send(server.server_port, body, token, path)
                unchanged = before == snapshot()
                actual = result.get("error", {}).get("code", "OK")
                passed = (status == expected and actual == code and result.get("ok") is False and unchanged)
                rows.append(dict(number=number, label=label, role=role, body=body, path=path,
                                 expected=f"{expected} {code}", actual=f"{status} {actual}",
                                 unchanged=unchanged, passed=passed, response=result,
                                 before=start, after=metrics()))
            # 对照订单放在所有反例之后，使用完全相同的 HTTP 下单接口。
            control = dict(before=metrics())
            status, reply = send(server.server_port, request("control", "order.ship", items={"A": 2, "B": 1}),
                                 console.code, "/api/tools/call")
            control["accepted"] = status == 200
            if status == 200:
                server.engine.warp(1)
                control["dispatch"] = metrics()
                server.engine.warp(120)
                control["after"] = metrics()
            else:
                control["reason"] = reply["error"]["message"]
            return rows, control
        finally:
            server.shutdown()
            worker.join()
            server.engine.close()

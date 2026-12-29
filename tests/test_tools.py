"""本机内存仿真及本机 HTTP 防护回归，不需要模型或外部仓库。"""
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

from agent.tools import WarehouseTools, Tool
from scripts.tool_demo import request, run, send
from server.tool_api import serve_tools


class GatewayTests(unittest.TestCase):
    def setUp(self):
        self.tools = WarehouseTools()
        self.order = request("once", "order.ship", items={"A": 2, "B": 1})

    def ship(self):
        return self.tools.call(self.order, "dispatcher")

    def test_registry_descriptions_are_filtered_and_detached(self):
        registry = self.tools.registry
        self.assertEqual(registry.describe("unknown"), [])
        viewer = registry.describe("viewer")
        self.assertEqual([t["name"] for t in viewer], ["inventory.query"])
        self.assertEqual(len(registry.describe("dispatcher")), 3)
        viewer[0]["parameters"]["properties"]["sku"]["enum"].append("Z")
        status, _ = self.tools.call(request("x", "inventory.query", sku="Z"), "viewer")
        self.assertEqual(status, 400)
        with self.assertRaises(ValueError):
            registry.register(Tool("order.ship", "", {}, (), lambda: None))

    def test_rejected_before_dispatch(self):
        with patch("agent.tools.Orchestrator.submit") as submit:
            for role in ("viewer", "admin", "", None):
                self.assertEqual(self.tools.call(self.order, role)[0], 403)
            for items in ([], None, {}, {"Z": 1}, {"A": 0}, {"B": 31}, {"A": -1},
                          {"A": 1.0}, {"A": "1"}, {"A": False}, {"A": {"qty": 3}},
                          {"A": 30, "B": 1}, {"A": 1, "role": "dispatcher"}):
                with self.subTest(items=items):
                    payload = request("x", "order.ship", items=items)
                    self.assertEqual(self.tools.call(payload, "dispatcher")[0], 400)
            submit.assert_not_called()

    def test_envelope_and_order_id(self):
        for payload in ([], None, {}, {**self.order, "request_id": " "},
                        {**self.order, "request_id": "x" * 65}, {**self.order, "tool": []},
                        {**self.order, "arguments": "A"}, {**self.order, "timeout": 30},
                        request("x", "order.get", order_id="#001 extra")):
            self.assertEqual(self.tools.call(payload, "dispatcher")[0], 400)
        self.assertEqual(self.tools.call(request("x", "order.get", order_id="#123"),
                                         "dispatcher")[0], 404)

    def test_concurrent_retry_is_atomic(self):
        with ThreadPoolExecutor(max_workers=6) as pool:
            results = list(pool.map(lambda _: self.ship(), range(6)))
        self.assertEqual([s for s, _ in results], [200] * 6)
        self.assertEqual(sum(r["replayed"] for _, r in results), 5)
        self.assertEqual({r["result"]["order_id"] for _, r in results}, {"#001"})
        self.assertEqual(self.tools._orch.stats["items"], 3)

    def test_replay_is_not_a_mutable_order_reference(self):
        _, first = self.ship()
        first["result"]["shipped"]["A"] = 99
        self.order["arguments"]["items"] = {"B": 1, "A": 2}
        _, replay = self.ship()
        self.assertTrue(replay["replayed"])
        self.assertEqual(replay["result"]["shipped"]["A"], 2)
        self.assertEqual(self.tools._orch.history[0]["shipped"]["A"], 2)

    def test_deadline_during_simulation_discards_work_and_allows_retry(self):
        original = self.tools._orch
        # 进入第一帧后让时钟超过 3 秒预算，无需真实等待。
        with patch("agent.tools.time.monotonic", side_effect=[0, 0, 0, 4]):
            status, result = self.ship()
        self.assertEqual((status, result["error"]["code"]), (504, "TIMEOUT"))
        self.assertIs(self.tools._orch, original)
        self.assertEqual(original.w.time, 0)
        self.assertFalse(self.tools._receipts)
        self.assertFalse(self.ship()[1]["replayed"])

    def test_deadline_before_commit(self):
        from agent.orchestrator import Orchestrator
        tick = Orchestrator.tick
        now = [0]

        def finish_then_expire(orch):
            tick(orch)
            if orch.history:
                now[0] = 4

        with patch.object(Orchestrator, "tick", finish_then_expire), \
                patch("agent.tools.time.monotonic", side_effect=lambda: now[0]):
            status, data = self.ship()
        self.assertEqual((status, data["error"]["code"]), (504, "TIMEOUT"))
        self.assertFalse(self.tools._orch.history)
        self.assertFalse(self.tools._receipts)

    def test_lock_timeout(self):
        self.tools.timeout = 0.005
        with self.tools._lock:
            self.assertEqual(self.ship()[0], 504)
        self.assertEqual(self.tools._orch.w.time, 0)

    def test_unexpected_error_is_redacted_and_rolled_back(self):
        with patch("agent.tools.Orchestrator.tick", side_effect=RuntimeError("private details")):
            status, data = self.ship()
        self.assertEqual(status, 500)
        self.assertNotIn("private details", json.dumps(data))
        self.assertFalse(self.tools._orch.orders)
        self.assertFalse(self.tools._receipts)
        self.assertEqual(self.tools._orch.w.time, 0)

    def test_partial_delivery_is_rolled_back(self):
        original = self.tools._orch
        before = [dict(r.stock) for r in original.w.racks]
        status, data = self.tools.call(request("short", "order.ship", items={"E": 30}), "dispatcher")
        self.assertEqual((status, data["error"]["code"]), (409, "INCOMPLETE"))
        self.assertEqual([r.stock for r in self.tools._orch.w.racks], before)
        self.assertFalse(self.tools._orch.history)
        self.assertEqual(self.tools._orch.w.time, 0)
        self.assertEqual(self.ship()[1]["result"]["order_id"], "#001")

    def test_maximum_order(self):
        payload = request("full", "order.ship", items={"A": 10, "B": 10, "C": 10})
        status, data = self.tools.call(payload, "dispatcher")
        self.assertEqual(status, 200)
        self.assertEqual(data["result"]["shipped"], payload["arguments"]["items"])


class HttpTests(unittest.TestCase):
    def test_attack_matrix_and_positive_controls(self):
        summary = run(verbose=False)
        self.assertEqual(len(summary["cases"]), 14)
        self.assertEqual(summary["before"], summary["blocked"])
        self.assertEqual(summary["after"], summary["final"])

    def test_read_only_default_and_json_boundary(self):
        with serve_tools(0) as server:
            worker = threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True)
            worker.start()
            try:
                port = server.server_port
                status, data = send(port, path="/api/tools")
                self.assertEqual(status, 200)
                self.assertEqual([t["name"] for t in data["tools"]], ["inventory.query"])
                self.assertEqual(send(port, path="/api/tools", token="bogus")[0], 401)
                for path in ("/api/reset", "/api/warp?seconds=90", "/api/state", "/api/memory"):
                    self.assertEqual(send(port, path=path)[0], 404)
                for raw in ("{", "null", "[]", '{"tool":"a","tool":"b"}', '{"q":NaN}',
                            "[" * 1200 + "]" * 1200):
                    self.assertEqual(send(port, raw)[0], 400)
                self.assertEqual(send(port, "x" * 4097)[0], 413)
            finally:
                server.shutdown()
                worker.join()

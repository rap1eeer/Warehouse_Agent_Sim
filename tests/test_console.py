"""覆盖网页按钮使用的真实 HTTP 路径。"""
import json
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor

from agent.tool_cases import request
from scripts.tool_demo import send
from server.app import serve


class ConsoleTests(unittest.TestCase):
    def setUp(self):
        srv = self.server = serve(0, memory_enabled=False, offline=True)
        self.token = srv.console.code
        thread = threading.Thread(target=srv.serve_forever, args=(0.02,), daemon=True)
        thread.start()
        self.addCleanup(srv.engine.close)
        self.addCleanup(srv.server_close)
        self.addCleanup(thread.join)
        self.addCleanup(srv.shutdown)
        self.order = request("test1", "order.ship", items={"A": 2, "B": 1})

    def api(self, path, body=None, admin=False, expected=200):
        status, reply = send(self.server.server_port, body, self.token if admin else None, "/api/"+path)
        self.assertEqual(status, expected, reply)
        return reply

    def config(self, name, roles, enabled=True, expected=200):
        return self.api("tools/manage", dict(action="configure", name=name, roles=roles,
                                             enabled=enabled), True, expected)

    def test_stock_access_and_totals(self):
        self.api("inventory", expected=403)
        report = self.api("inventory", admin=True)
        self.assertEqual(report["totals"]["available"], 202)
        self.assertEqual([r["on_hand"] for r in report["rows"]], [51, 33, 50, 42, 26])
        for row in report["rows"]:
            self.assertEqual(sum(r["qty"] for r in row["racks"]), row["available"])
        self.config("inventory.query", ["viewer"])
        self.api("inventory", admin=True, expected=403)
        self.config("inventory.query", ["dispatcher"], enabled=False)
        self.assertEqual(self.api("inventory", admin=True, expected=403)["error"]["code"], "DISABLED")

    def test_stock_tracks_queue_transit_and_delivery(self):
        for i in range(3):
            self.api("tools/call", request(f"job{i}", "order.ship", items={"E": 3}), True)
        totals = self.api("inventory", admin=True)["totals"]
        self.assertEqual((totals["reserved"], totals["queued"]), (6, 3))
        self.api("command", {"text": "取 18 件 SKU-E"}, True, 409)
        in_transit = False
        for _ in range(24):
            self.server.engine.warp(5)
            t = self.api("inventory", admin=True)["totals"]
            self.assertEqual(t["available"], 193)
            self.assertEqual(t["on_hand"] + t["moving"] + t["delivered"], 202)
            in_transit |= t["moving"] > 0
        self.assertTrue(in_transit)
        self.assertEqual(t["delivered"], 9)
        self.api("reset", {}, True)
        reset = self.api("inventory", admin=True)["totals"]
        self.assertEqual((reset["delivered"], reset["available"]), (0, 202))

    def test_insufficient_stock_never_submits(self):
        order = request("large", "order.ship", items={"E": 27})
        for endpoint in ("tools/validate", "tools/call"):
            reply = self.api(endpoint, order, True, 409)
            self.assertEqual(reply["error"]["code"], "INSUFFICIENT_STOCK")
        self.assertFalse(self.server.engine.orch.orders)
        self.assertEqual(self.api("inventory", admin=True)["totals"]["available"], 202)

    def test_concurrent_reservations_and_replay(self):
        orders = [request(f"job{i}", "order.ship", items={"E": 20}) for i in range(2)]
        with ThreadPoolExecutor(2) as pool:
            replies = list(pool.map(lambda body: send(self.server.server_port, body, self.token,
                                                      "/api/tools/call"), orders))
        statuses = [status for status, _ in replies]
        self.assertEqual(sorted(statuses), [200, 409])
        winner = orders[statuses.index(200)]
        self.assertTrue(self.api("tools/call", winner, True)["replayed"])
        self.assertEqual(self.api("inventory", admin=True)["totals"]["reserved"], 20)

    def test_readonly_cannot_write_or_manage(self):
        self.api("command", {"text": "取 2 件 SKU-A"}, expected=403)
        self.api("tools/call", self.order, expected=403)
        self.api("tools/manage", {"action": "remove", "name": "order.get"}, expected=403)
        self.api("reset", {}, expected=403)
        self.api("warp?seconds=60", expected=403)
        self.config("order.ship", ["viewer"], expected=403)
        self.assertEqual(self.server.engine.orch.orders, [])
        public = self.api("console")
        self.assertNotIn(self.token, json.dumps(public))
        self.assertEqual(public["counts"], {"blocked": 2})
        self.assertEqual(public["role"], "viewer")

    def test_register_grant_disable_remove(self):
        name = "stock.current"
        registration = dict(action="register", template="inventory.summary", name=name)
        self.api("tools/manage", registration, True)
        self.api("tools/manage", registration, True, 409)
        query = request("r", name)
        self.api("tools/call", query, expected=403)
        self.config(name, ["viewer", "dispatcher"])
        self.assertEqual(self.api("tools/call", query)["result"]["A"], 51)
        self.config(name, ["viewer"], enabled=False)
        self.assertEqual(self.api("tools/call", query, expected=403)["error"]["code"], "DISABLED")
        self.api("tools/manage", {"action": "remove", "name": name}, True)
        self.api("tools/call", query, True, 404)
        self.api("tools/manage", {"action": "remove", "name": "order.ship"}, True, 403)

    def test_approved_templates_only(self):
        for name, template in (("invalid name", "inventory.summary"), ("test.func", "missing"),
                               ("bad.123", "fleet.status")):
            self.api("tools/manage", dict(action="register", template=template, name=name), True, 400)
        for name in ("fleet.status", "order.stats"):
            self.api("tools/manage", dict(action="register", template=name, name=name), True)
            result = self.api("tools/call", request("query", name), True)["result"]
            self.assertTrue(result)

    def test_revocation_precedes_call_and_replay(self):
        self.api("tools/call", self.order, True)
        self.config("order.ship", [])
        self.api("tools/call", self.order, True, 403)
        self.api("command", {"text": "取 1 件 SKU-A"}, True, 403)
        self.config("order.ship", ["dispatcher"])
        self.assertTrue(self.api("tools/call", self.order, True)["replayed"])
        self.assertEqual(len(self.server.engine.orch.orders), 1)

    def test_validation_does_not_execute(self):
        self.api("tools/validate", self.order, True)
        self.api("tools/validate", request("b", "order.ship", items={"B": 17, "C": 14}), True, 400)
        self.assertFalse(self.server.engine.orch.orders)
        self.assertEqual(self.api("console")["counts"], {})
        self.assertFalse(self.api("tools/call", self.order, True)["replayed"])

    def test_structured_and_text_share_receipt(self):
        body = dict(text="取 2 件 SKU-A 和 1 件 SKU-B 送到出库口", request_id="test1")
        first = self.api("command", body, True)
        self.assertEqual(first["result"]["order_id"], "#001")
        self.assertTrue(self.api("tools/call", self.order, True)["replayed"])
        self.api("command", {**body, "text": "SKU-A×3"}, True, 409)
        self.api("warp?seconds=120", admin=True)
        item = self.api("tools/call", request("r", "order.get", order_id="#001"), True)
        self.assertEqual(item["result"]["shipped"], {"A": 2, "B": 1})
        self.assertEqual(self.api("console")["counts"], {"success": 2, "blocked": 1, "replayed": 1})

    def test_strict_text_and_request_body(self):
        for text in ("取 -2 件 SKU-A", "取 1.5 件 SKU-A", "取 0 件 SKU-A", "取 1 件 SKU-A 以及其他指令",
                     "取 1 件 SKU-Z", "取 17 件 SKU-A 和 14 件 SKU-B", "取 1 件 SKU-A、", None):
            self.api("command", {"text": text}, True, 400)
        self.api("command", {"text": "取 1 件 SKU-A", "role": "dispatcher"}, True, 400)
        self.api("command", '{"text":"取 1 件 SKU-A","text":"取 2 件 SKU-B"}', True, 400)
        self.assertFalse(self.server.engine.orch.orders)
        self.api("command", {"text": "取 两 件 SKU-A、1 件 SKU-B"}, True)
        self.assertEqual(self.server.engine.orch.orders[0]["req"], {"A": 2, "B": 1})

    def test_concurrent_command(self):
        with ThreadPoolExecutor(max_workers=5) as pool:
            results = list(pool.map(lambda _: self.api("tools/call", self.order, True), range(5)))
        self.assertEqual(sum(r["replayed"] for r in results), 4)
        self.assertEqual(len(self.server.engine.orch.orders), 1)

    def test_test_matrix_is_isolated_and_tracks_policy(self):
        self.api("tools/call", self.order, True)
        orch = self.server.engine.orch
        before = [r.stock.copy() for r in orch.w.racks]
        rows = self.api("tools/tests", {})["tests"]
        self.assertEqual(len(rows), 16)
        baseline = self.api("console")["control"]
        self.assertGreater(baseline["dispatch"]["vehicles"], 0)
        self.assertEqual(baseline["after"]["delivered"], 3)
        self.assertEqual(baseline["after"]["stored"], 199)
        self.assertTrue(all(r["before"] == r["after"] for r in rows))
        self.assertTrue(all(r["passed"] for r in rows))
        self.config("inventory.query", [], enabled=False)
        changed = self.api("tools/tests", {})["tests"]
        query = next(row for row in changed if row["number"] == "B08")
        self.assertFalse(query["passed"])
        self.assertEqual(query["actual"], "403 DISABLED")
        self.assertEqual(self.api("console")["counts"], {"success": 1})
        self.assertEqual([r.stock for r in orch.w.racks], before)
        self.assertEqual(orch.w.time, 0)
        self.assertEqual(len(orch.orders), 1)

    def test_receive_permissions_validation_and_preview(self):
        req = request("recv1", "stock.receive", items={"E": 6})
        self.api("tools/call", req, expected=403)
        self.config("stock.receive", ["viewer", "dispatcher"], expected=403)
        for bad in ({"B": 0}, {"A": True}, {"X": 2}, {"B": 9, "A": 22}):
            self.api("tools/call", request("bad", "stock.receive", items=bad), True, 400)
        self.api("tools/validate", req, True)
        self.assertEqual(self.api("inventory", admin=True)["totals"]["inbound"], 0)
        self.config("stock.receive", ["dispatcher"], enabled=False)
        self.api("tools/call", req, True, 403)

    def test_receiving_is_idempotent_and_stock_waits_for_storage(self):
        req = request("recv2", "stock.receive", items={"E": 6})
        answer = self.api("tools/call", req, True)
        self.assertEqual(answer["result"]["order_id"], "IN-001")
        self.assertTrue(self.api("tools/call", req, True)["replayed"])
        self.server.engine.warp(1)
        t = self.api("inventory", admin=True)["totals"]
        self.assertEqual((t["available"], t["received"], t["inbound"]), (202, 0, 6))
        self.api("tools/call", request("later", "order.ship", items={"E": 27}), True, 409)
        self.server.engine.warp(90)
        t = self.api("inventory", admin=True)["totals"]
        self.assertEqual((t["available"], t["received"], t["inbound"]), (208, 6, 0))
        self.api("tools/call", request("later", "order.ship", items={"E": 27}), True)
        self.server.engine.warp(300)
        self.assertEqual(self.server.engine.orch.stats["items"], 27)
        self.api("reset", {}, True)
        self.assertEqual(self.api("inventory", admin=True)["totals"]["received"], 0)

    def test_large_order_uses_both_stations_with_one_receipt(self):
        items = {"A": 5, "B": 5, "C": 4, "D": 3, "E": 3}
        self.api("tools/call", request("large", "order.ship", items=items), True)
        engine = self.server.engine
        engine.warp(1)
        self.assertEqual(engine.orch.station_units, {"S1": 10, "S2": 10})
        self.assertEqual({s.job_station for s in engine.world.shuttles}, {"S1", "S2"})
        self.assertEqual({s.order_id for s in engine.world.stations}, {"#001"})
        engine.warp(105)
        result = self.api("tools/call", request("q", "order.get", order_id="#001"), True)["result"]
        self.assertEqual(result["status"], "done")
        self.assertEqual(result["shipped"], items)
        self.assertEqual(engine.orch.stats["done"], 1)
        self.assertFalse(any(s.order_id for s in engine.world.stations))

    def test_later_small_order_uses_other_station(self):
        self.api("tools/call", self.order, True)
        self.server.engine.warp(90)
        self.api("command", {"text": "取 2 件 SKU-A"}, True)
        self.assertEqual(self.server.engine.orch.orders[0]["station"], "S2")

    def test_mixed_jobs_reconcile_every_second(self):
        self.api("tools/call", request("in", "stock.receive", items={"A": 4, "B": 8}), True)
        self.api("tools/call", request("out", "order.ship", items={"A": 6, "E": 10}), True)
        engine = self.server.engine
        engine.warp(1)
        self.assertEqual(self.api("tools/call", self.order, True)["result"]["status"], "queued")
        for _ in range(250):
            engine.warp(1)
            t = self.server.console.inventory("dispatcher")["totals"]
            self.assertEqual(t["received"] + t["inbound"], 12)
            self.assertEqual(t["on_hand"] + t["moving"] + t["delivered"], 202 + t["received"])
            if not engine.orch.orders and not engine.orch.receiving.active:
                break
        self.assertEqual((t["available"], t["delivered"]), (195, 19))
        self.assertEqual(engine.orch.stats["done"], 2)

    def test_full_single_sku_needs_repeat_rack_trips(self):
        self.api("tools/call", request("all", "order.ship", items={"E": 26}), True)
        self.server.engine.warp(300)
        self.assertEqual(self.server.engine.orch.delivered_by_sku, {"E": 26})
        self.assertEqual(self.server.engine.orch.stats["failed"], 0)

    def test_bad_auth_and_bounded_logs(self):
        status, response = send(self.server.server_port, self.order, "invalid")
        self.assertEqual((status, response["error"]["code"]), (401, "UNAUTHORIZED"))
        for _ in range(123):
            self.server.console.record("viewer", "inventory.query", "success", "OK", "test")
        self.assertEqual(len(self.api("console")["logs"]), 120)
        self.assertEqual(self.api("console")["counts"]["success"], 123)

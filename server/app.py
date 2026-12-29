"""零依赖 HTTP 服务：静态页面 + 状态轮询 + 命令接口。

仿真不跑后台线程，而是「有人来取状态时按真实时间推进」——
请求串行修改仿真状态；持久化只在任务边界进行。
"""

from __future__ import annotations

import json
import os
import re
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent.agent import WarehouseAgent
from agent.config import load_env
from agent.llm import LLMClient
from sim.world import World
from agent.tools import ToolError
from server.console import Console, exact
from server.tool_api import read_request

load_env()

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"

def experiment_reports(directory=None):
    # 分享包只附公开汇总；本机新实验若同名，则优先显示本机结果。
    directories=[Path(directory)] if directory is not None else [ROOT/'examples'/'experiments',ROOT/'data'/'experiments']
    paths={path.parent.name:path for folder in directories for path in sorted(folder.glob('*/results.json'))}
    items=[]
    for _,path in sorted(paths.items(), reverse=True):
        try:
            result=json.loads(path.read_text(encoding='utf-8'))
            analysis_path=path.with_name('analysis.json')
            analysis=json.loads(analysis_path.read_text(encoding='utf-8')) if analysis_path.exists() else {}
            metadata={**result['metadata'], 'returned_models':sorted({r.get('returned_model','') for r in result['runs'] if r.get('returned_model')})}
            items.append({'id':path.parent.name,'metadata':metadata,
                          'groups':analysis.get('groups',result['aggregate']),
                          'audit':analysis.get('memory_audit'),
                          'report_url':'/experiment-report/'+path.parent.name})
        except (OSError,ValueError,KeyError):
            continue  # 写入尚未完成的报告下一次刷新时读取
    return items

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
}


class Engine:
    def __init__(self, db_path=None, memory_enabled=True, offline=False, team_mode=False) -> None:
        self.db_path = db_path
        self.memory_enabled = memory_enabled
        self.team_mode = team_mode
        self.closed = False
        self.llm = LLMClient(key="" if offline else None)
        self.world = World(seed=7)
        self.agent = WarehouseAgent(self.world, self.llm if self.llm.enabled else None, db_path, memory_enabled,
                                    team_mode=team_mode)
        self.orch = self.agent.orch
        self.orch.strict_items = self.orch.parallel = True
        self.lock = threading.Lock()
        self.last = time.monotonic()
        self.speed = 1.0
        self.paused = False
        self.ticks = 0

    def _step_loop(self, dt: float) -> None:
        sub = 1.0 / 60.0
        while dt > 1e-6:
            h = min(sub, dt)
            self.world.step(h)
            self.orch.tick()
            self.ticks += 1
            dt -= h

    def advance(self) -> None:
        now = time.monotonic()
        dt = now - self.last
        self.last = now
        if self.paused:
            return
        dt = min(dt, 0.3) * self.speed
        self._step_loop(dt)

    def state(self) -> dict:
        with self.lock:
            self.advance()
            snap = self.world.snapshot()
            snap.update(self.orch.snapshot())
            snap["paused"] = self.paused
            snap["speed"] = self.speed
            snap["llm"] = self.llm.model if self.llm.enabled else "规则解析"
            snap["ticks"] = self.ticks
            return snap
    def command(self, text: str) -> dict:
        with self.lock:
            self.advance()
            res = self.orch.submit(text)
            res["orders"] = self.orch.orders
            return res

    def control(self, speed=None, paused=None) -> dict:
        with self.lock:
            self.advance()
            if speed is not None:
                self.speed = max(0.25, min(8.0, float(speed)))
            if paused is not None:
                self.paused = bool(paused)
            return {"speed": self.speed, "paused": self.paused}

    def warp(self, seconds: float) -> dict:
        """快进：调试和截图用，不影响正常按真实时间推进。"""
        with self.lock:
            self._step_loop(max(0.0, min(600.0, seconds)))
            return {"time": round(self.world.time, 2), "ticks": self.ticks}

    def reset(self) -> dict:
        """重开一局：演示前想从干净状态开始就调这个。"""
        with self.lock:
            self.agent.shutdown('重开仿真：未完成订单归档为interrupted')
            self.world = World(seed=7)
            self.agent = WarehouseAgent(self.world, self.llm if self.llm.enabled else None,
                                        self.db_path, self.memory_enabled,
                                        team_mode=self.team_mode)
            self.orch = self.agent.orch
            self.orch.strict_items = self.orch.parallel = True
            self.last = time.monotonic()
            self.ticks = 0
            self.paused = False
            return {"ok": True}

    def memory(self):
        with self.lock:
            return self.agent.memory.inspect()

    def close(self):
        with self.lock:
            if not self.closed:
                self.agent.shutdown()
                self.closed = True


class Handler(BaseHTTPRequestHandler):
    engine: Engine = None  # type: ignore[assignment]
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):  # 静音访问日志
        pass

    # ---------------- 工具 ----------------

    def _json(self, obj, code: int = 200) -> None:
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _file(self, path: Path) -> None:
        if not path.is_file():
            self.send_error(404)
            return
        body = path.read_bytes()
        self.send_response(200)
        self.send_header("Content-Type", MIME.get(path.suffix, "application/octet-stream"))
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def _authorized(self):
        role = self.server.console.identity(self.headers)
        if role != "dispatcher":
            raise ToolError("FORBIDDEN", "需要调度员身份，请先解锁。", 403)
        return role

    def _api_error(self, error, name, role, kind):
        outcome = "failed" if error.status >= 500 or error.code in ("ORDER_REJECTED", "ORDER_NOT_FOUND") else "blocked"
        self.server.console.record(role, name, outcome, error.code, str(error), kind)
        self._json(error.response(), error.status)

    # ---------------- 路由 ----------------

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
        if path in ("/api/console", "/api/tools", "/api/warp", "/api/inventory"):
            console = self.server.console
            try:
                role = console.identity(self.headers)
                if path == "/api/inventory":
                    self._json(console.inventory(role))
                    return
                if path == "/api/console":
                    self._json(console.snapshot(role))
                    return
                if path == "/api/tools":
                    with console.lock:
                        self._json({"ok": True, "tools": console.registry.describe(role)})
                    return
                self._authorized()
            except ToolError as error:
                self._api_error(error, path, "viewer", "policy")
                return
        if path == '/experiments':
            self._file(WEB / 'experiments.html')
            return
        if path == '/api/experiments':
            self._json(experiment_reports())
            return
        if path.startswith('/experiment-report/'):
            name=path[len('/experiment-report/'):]
            if not re.fullmatch(r'[A-Za-z0-9_-]+',name):
                self.send_error(400)
                return
            for base in (ROOT/'data'/'experiments',ROOT/'examples'/'experiments'):
                for filename in ('analysis.html','report.html'):
                    target=base/name/filename
                    if target.is_file():
                        self._file(target)
                        return
            self.send_error(404)
            return
        if path == '/api/memory':
            self._json(self.engine.memory())
            return
        if path == '/memory':
            self._file(WEB / 'memory.html')
            return
        if path == "/api/state":
            self._json(self.engine.state())
            return
        if path == "/api/warp":
            secs = 0.0
            for part in query.split("&"):
                if part.startswith("seconds="):
                    try:
                        secs = float(part.split("=", 1)[1])
                    except ValueError:
                        secs = 0.0
            self._json(self.engine.warp(secs))
            return
        if path in ("/", "/index.html"):
            self._file(WEB / "index.html")
            return
        rel = path.lstrip("/")
        target = (WEB / rel).resolve()
        if WEB.resolve() not in target.parents and target != WEB.resolve():
            self.send_error(403)
            return
        self._file(target)

    def do_POST(self) -> None:
        path = self.path.split("?")[0]
        self.close_connection = True
        self.connection.settimeout(8)
        console = self.server.console
        kind = "call" if path in ("/api/command", "/api/tools/call") else (
            "check" if path == "/api/tools/validate" else "policy")
        name = "order.ship" if path == "/api/command" else "request"
        role = "viewer"
        try:
            role = console.identity(self.headers)
            data = read_request(self)
            if path in ("/api/command", "/api/tools/call", "/api/tools/validate"):
                if path != "/api/command" and type(data) is dict:
                    tool = data.get("tool")
                    if type(tool) is str and re.fullmatch(r"[a-z][a-z0-9_.]{0,63}", tool):
                        name = tool
                self._json(console.call(role, data, path == "/api/command", path == "/api/tools/validate"))
            elif path == "/api/tools/manage":
                self._authorized()
                self._json(console.manage(data))
            elif path == "/api/tools/tests":
                exact(data, ())
                self._json(console.run_tests())
            elif path == "/api/control":
                if (type(data) is not dict or not data or data.keys() - {"speed", "paused"}
                        or ("paused" in data and type(data["paused"]) is not bool)
                        or ("speed" in data and (type(data["speed"]) not in (int, float)
                                                  or not 0.25 <= data["speed"] <= 8))):
                    raise ToolError("INVALID_ARGUMENT", "请检查暂停或倍速参数。")
                self._json(self.engine.control(data.get("speed"), data.get("paused")))
            elif path == "/api/reset":
                self._authorized()
                exact(data, ())
                with console.lock:
                    result = self.engine.reset()
                    console.receipts.clear()
                self._json(result)
            else:
                raise ToolError("NOT_FOUND", "接口不存在。", 404)
        except ToolError as error:
            self._api_error(error, name, role, kind)
        except (BrokenPipeError, ConnectionResetError):
            return
        except Exception:
            self._api_error(ToolError("INTERNAL_ERROR", "服务异常，请核对现场状态。", 500),
                            name, role, kind)


class _Server(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 会让两个进程同时绑同一个端口，
    # 请求被随机分到新旧两套代码 —— 调试时极其误导，所以关掉。
    allow_reuse_address = os.name != "nt"


def serve(port: int = 8777, speed: float = 1.0, db_path=None, memory_enabled=True,
          code=None, offline=False, team_mode=False) -> ThreadingHTTPServer:
    # 每个server使用自己的Handler类，测试或多实例不会共享engine。
    handler = type('WarehouseHandler', (Handler,), {})
    handler.engine = Engine(db_path, memory_enabled, offline, team_mode=team_mode)
    handler.engine.speed = max(0.25, min(8.0, float(speed)))
    try:
        server = _Server(("127.0.0.1", port), handler)
        server.engine = handler.engine
        server.console = Console(server.engine, code)
        return server
    except OSError:
        handler.engine.close()
        raise SystemExit(
            f"端口 {port} 已被占用（可能是上一轮没退出的进程）。\n"
            f"  换端口：python run.py --port {port + 1}\n"
            f"  或结束旧进程后再启动"
        )


def main() -> None:
    port = int(os.environ.get("PORT", "8777"))
    httpd = serve(port)
    print("本次调度员管理码", httpd.console.code)
    print(f"仓库调度 Agent 已启动 →  http://127.0.0.1:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.server_close()
        httpd.engine.close()


if __name__ == "__main__":
    main()

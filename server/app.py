"""零依赖 HTTP 服务：静态页面 + 状态轮询 + 命令接口。

仿真不跑后台线程，而是「有人来取状态时按真实时间推进」——
没人看就不算，也不会出现线程竞争，120 行的服务器足够撑起这个 demo。
"""

from __future__ import annotations

import json
import os
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

from agent.agent import WarehouseAgent
from agent.config import load_env
from agent.llm import LLMClient
from sim.world import World

load_env()

ROOT = Path(__file__).resolve().parents[1]
WEB = ROOT / "web"

MIME = {
    ".html": "text/html; charset=utf-8",
    ".js": "text/javascript; charset=utf-8",
    ".css": "text/css; charset=utf-8",
    ".svg": "image/svg+xml",
    ".png": "image/png",
    ".json": "application/json; charset=utf-8",
}


class Engine:
    def __init__(self) -> None:
        self.llm = LLMClient()
        self.world = World(seed=7)
        self.agent = WarehouseAgent(self.world, self.llm if self.llm.enabled else None)
        self.orch = self.agent.orch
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
            self.world = World(seed=7)
            self.agent = WarehouseAgent(self.world, self.llm if self.llm.enabled else None)
            self.orch = self.agent.orch
            self.last = time.monotonic()
            self.ticks = 0
            return {"ok": True}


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

    def _body(self) -> dict:
        n = int(self.headers.get("Content-Length") or 0)
        if n <= 0:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode("utf-8"))
        except (json.JSONDecodeError, UnicodeDecodeError):
            return {}

    # ---------------- 路由 ----------------

    def do_GET(self) -> None:
        path, _, query = self.path.partition("?")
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
        data = self._body()
        if path == "/api/command":
            text = str(data.get("text", ""))
            self._json(self.engine.command(text))
            return
        if path == "/api/control":
            self._json(self.engine.control(data.get("speed"), data.get("paused")))
            return
        if path == "/api/reset":
            self._json(self.engine.reset())
            return
        self.send_error(404)


class _Server(ThreadingHTTPServer):
    # Windows 上 SO_REUSEADDR 会让两个进程同时绑同一个端口，
    # 请求被随机分到新旧两套代码 —— 调试时极其误导，所以关掉。
    allow_reuse_address = os.name != "nt"


def serve(port: int = 8777, speed: float = 1.0) -> ThreadingHTTPServer:
    Handler.engine = Engine()
    Handler.engine.speed = max(0.25, min(8.0, float(speed)))
    try:
        return _Server(("127.0.0.1", port), Handler)
    except OSError:
        raise SystemExit(
            f"端口 {port} 已被占用（可能是上一轮没退出的进程）。\n"
            f"  换端口：python run.py --port {port + 1}\n"
            f"  或结束旧进程后再启动"
        )


def main() -> None:
    port = int(os.environ.get("PORT", "8777"))
    httpd = serve(port)
    print(f"仓库调度 Agent 已启动 →  http://127.0.0.1:{port}")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()

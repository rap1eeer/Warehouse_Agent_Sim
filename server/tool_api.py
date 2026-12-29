"""独立的本机工具接口，不挂载网页控制路由，不加载数据库或模型。"""
from __future__ import annotations

import json
import os
import secrets
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from agent.tools import ToolError, WarehouseTools

MAX_BODY = 4096


def unique_object(pairs):
    result = {}
    for key, value in pairs:
        if key in result:
            raise ToolError("DUPLICATE_KEY", "JSON 对象含有重复字段。")
        result[key] = value
    return result


def invalid_number(value):
    raise ValueError("不接受非有限数字")


class ToolHandler(BaseHTTPRequestHandler):
    def log_message(self, fmt, *args):
        pass  # 不将请求内容或凭证写入访问日志

    def setup(self):
        super().setup()
        self.connection.settimeout(5)

    def reply(self, status, payload):
        body = json.dumps(payload, ensure_ascii=False, allow_nan=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        self.wfile.write(body)

    def role(self):
        auth = self.headers.get_all("Authorization", [])
        if not auth:
            return "viewer"
        token = self.server.dispatcher_token
        if (len(auth) == 1 and token and auth[0].isascii()
                and secrets.compare_digest(auth[0], "Bearer " + token)):
            return "dispatcher"
        raise ToolError("UNAUTHORIZED", "调度凭证无效。", 401)

    def read_request(self):
        return read_request(self)

    def dispatch(self):
        try:
            role = self.role()
            tools = self.server.tools
            if self.command == "GET" and self.path == "/api/tools":
                self.reply(200, {"ok": True, "tools": tools.registry.describe(role)})
            elif self.command == "POST" and self.path == "/api/tools/call":
                self.reply(*tools.call(self.read_request(), role))
            else:
                raise ToolError("NOT_FOUND", "工具模式未开放该接口。", 404)
        except ToolError as error:
            self.reply(error.status, error.response())

    do_GET = do_POST = dispatch


def read_request(handler):
    if handler.headers.get_content_type() != "application/json":
        raise ToolError("MEDIA_TYPE", "请发送 application/json。", 415)
    sizes = handler.headers.get_all("Content-Length", [])
    if ("Transfer-Encoding" in handler.headers or len(sizes) != 1
            or not sizes[0].isascii() or not sizes[0].isdigit()):
        raise ToolError("INVALID_LENGTH", "需要唯一且有效的 Content-Length。")
    if len(sizes[0]) > 5 or int(sizes[0]) > MAX_BODY:
        raise ToolError("TOO_LARGE", "请求体不能超过 4096 字节。", 413)
    size = int(sizes[0])
    try:
        raw = handler.rfile.read(size)
        if len(raw) != size:
            raise ValueError
        return json.loads(raw.decode("utf-8"), object_pairs_hook=unique_object,
                          parse_constant=invalid_number)
    except (ValueError, RecursionError):
        raise ToolError("INVALID_JSON", "请检查 UTF-8 JSON 格式。") from None


class ToolServer(ThreadingHTTPServer):
    allow_reuse_address = os.name != "nt"


def serve_tools(port=8777, token=None):
    if token and (not token.isascii() or not token.isprintable() or " " in token or len(token) < 24):
        raise ValueError("请将 WAREHOUSE_TOOL_TOKEN 设置为至少 24 位的无空格可见 ASCII 字符。")
    server = ToolServer(("127.0.0.1", port), ToolHandler)
    server.dispatcher_token = token
    server.tools = WarehouseTools()
    return server


def main(port):
    token = os.environ.get("WAREHOUSE_TOOL_TOKEN")
    with serve_tools(port, token) as server:
        print(f"仓库工具目录 http://127.0.0.1:{server.server_port}/api/tools")
        print("已启用调度凭证" if token else "未设置 WAREHOUSE_TOOL_TOKEN，仅开放库存查询")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass

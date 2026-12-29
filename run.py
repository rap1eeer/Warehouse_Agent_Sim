"""启动入口：python run.py [--port 8777] [--no-open] [--no-llm] [--speed 1]"""

from __future__ import annotations

import argparse
import os
import sys
import threading
import webbrowser
from pathlib import Path

ROOT = Path(__file__).resolve().parent
sys.path.insert(0, str(ROOT))

from agent.config import load_env  # noqa: E402


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--port", type=int, default=8777)
    ap.add_argument("--tools-only", action="store_true", help="仅运行独立的仓库工具接口，使用内存仿真")
    ap.add_argument("--auto-port", action="store_true", help="默认端口被占用时换用可用端口")
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--no-llm", action="store_true", help="强制走纯规则，用于和模型版做对照")
    ap.add_argument("--speed", type=float, default=1.0, help="初始倍速")
    ap.add_argument('--memory-db', help='SQLite记忆文件路径，默认 data/agent_memory.sqlite3')
    ap.add_argument('--no-memory', action='store_true', help='消融模式：不读写磁盘历史，不向模型提供历史或经验')
    ap.add_argument('--multi-agent', action='store_true', help='启用多 Agent 协同层（接单/调度/诊断 + 仲裁）')
    args = ap.parse_args()

    if args.tools_only:
        from server.tool_api import main as run_tools
        run_tools(args.port)
        return

    loaded = load_env()
    if args.no_llm:
        os.environ["LLM_API_KEY"] = ""
        os.environ['OPENAI_API_KEY'] = ''

    from server.app import serve  # 延后导入：Engine 在导入时就会读环境变量

    code = os.environ.get("WAREHOUSE_WEB_CODE")
    if code and (len(code) < 6 or not code.isascii() or not code.isprintable() or " " in code):
        ap.error("WAREHOUSE_WEB_CODE 至少需要 6 位可见 ASCII 字符，不能有空格")
    def start(port):
        return serve(port, speed=args.speed, db_path=args.memory_db,
                     memory_enabled=not args.no_memory, code=code, team_mode=args.multi_agent)
    try:
        httpd = start(args.port)
    except SystemExit:
        if not args.auto_port:
            raise
        httpd = start(0)
    httpd.console.classroom = not code

    if httpd.engine.llm.enabled:
        from agent.llm import LLMClient

        info = LLMClient().info()
        model_line = f"决策模型：{info['model']}（{info['base']}）"
    else:
        model_line = "决策模型：未配置，走纯规则"

    url = f"http://127.0.0.1:{httpd.server_port}"
    print("=" * 60)
    print("  仓库调度 Agent · 2D 仿真")
    print(f"  {url}")
    print(f"  {model_line}")
    if loaded:
        print(f"  已从 .env 读取 {len(loaded)} 项配置")
    if not code:
        print("  已启用课堂演示密码，请在页面右上角切换为调度员。", flush=True)
    else:
        print("  调度员管理码已从环境变量加载")
    print("  Ctrl+C 停止")
    print("=" * 60)

    if not args.no_open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.server_close()
        httpd.engine.close()


if __name__ == "__main__":
    main()

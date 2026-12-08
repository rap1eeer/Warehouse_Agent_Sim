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
    ap.add_argument("--no-open", action="store_true")
    ap.add_argument("--no-llm", action="store_true", help="强制走纯规则，用于和模型版做对照")
    ap.add_argument("--speed", type=float, default=1.0, help="初始倍速")
    args = ap.parse_args()

    loaded = load_env()
    if args.no_llm:
        os.environ["LLM_API_KEY"] = ""

    from server.app import serve  # 延后导入：Engine 在导入时就会读环境变量

    httpd = serve(args.port, speed=args.speed)

    if os.environ.get("LLM_API_KEY"):
        from agent.llm import LLMClient

        info = LLMClient().info()
        model_line = f"决策模型：{info['model']}（{info['base']}）"
    else:
        model_line = "决策模型：未配置，走纯规则"

    url = f"http://127.0.0.1:{args.port}"
    print("=" * 60)
    print("  仓库调度 Agent · 2D 仿真")
    print(f"  {url}")
    print(f"  {model_line}")
    if loaded:
        print(f"  已从 .env 读取 {len(loaded)} 项配置")
    print("  Ctrl+C 停止")
    print("=" * 60)

    if not args.no_open:
        threading.Timer(1.0, lambda: webbrowser.open(url)).start()

    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\n已停止")
    finally:
        httpd.shutdown()


if __name__ == "__main__":
    main()

"""Agent 决策演示：按真实节奏跑，让异步模型决策有机会被采纳。

用法：
    python scripts/agent_demo.py            # 2 倍速，约 1 分钟仿真
    python scripts/agent_demo.py --speed 1  # 1 倍速
"""

from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from agent.agent import WarehouseAgent  # noqa: E402
from agent.config import load_env  # noqa: E402
from agent.llm import LLMClient  # noqa: E402
from sim.world import World  # noqa: E402

CMDS = [
    "取 5 件 SKU-A、5 件 SKU-B、4 件 SKU-C、3 件 SKU-D、3 件 SKU-E 送到出库口",
    "尽快取 4 件 SKU-A、3 件 SKU-B、4 件 SKU-C、2 件 SKU-D 送到出库口",
]


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--speed", type=float, default=2.0)
    ap.add_argument("--limit", type=float, default=240.0)
    args = ap.parse_args()

    load_env()
    llm = LLMClient()
    print(f"模型：{llm.model}　端点：{llm.base}　可用：{llm.enabled}")

    world = World(seed=7)
    agent = WarehouseAgent(world, llm if llm.enabled else None)
    for c in CMDS:
        r = agent.orch.submit(c)
        print("submit ->", r.get("ok"), [o["id"] for o in agent.orch.orders])

    t_wall = time.monotonic()
    last_report = 0.0
    sub = 1.0 / 60.0
    while world.time < args.limit:
        world.step(sub)
        agent.orch.tick()
        real = time.monotonic() - t_wall
        target = world.time / max(0.1, args.speed)
        if target > real:
            time.sleep(min(0.02, target - real))
        if world.time - last_report >= 20:
            last_report = world.time
            st = agent.orch.stats
            print(
                f"[{world.time:5.1f}s] done={st['done']} fail={st['failed']} "
                f"trips={st['trips']} 决策={len(agent.decisions)} "
                f"订单={[(o['id'], o['station'], o['shipped']) for o in agent.orch.orders]}"
            )
        st = agent.orch.stats
        if st["done"] + st["failed"] >= len(CMDS):
            break

    print("\n===== 决策流水 =====")
    for d in agent.decisions:
        if d["kind"] == "parse":
            print(f"  [{d['t']:6.1f}] 解析 → {d['req']} 优先级={d['priority']}  {d['reason']}")
        elif d["kind"] == "rank":
            print(f"  [{d['t']:6.1f}] 派工权重 {d['weights']} defer={d['defer']}  {d['reason']}")
        else:
            print(
                f"  [{d['t']:6.1f}] 归因 {d['order']} → {d['cause']}/{d['action']} "
                f"(conf {d['confidence']:.2f})  {d['reason']}"
            )

    print("\n===== 统计 =====")
    info = agent.info()
    print(" llm   :", info.get("llm", {}).get("stats"))
    print(" 顾问  :", info.get("advisor"))
    print(" 记忆  :", info.get("memory"))
    print(" 调度  :", agent.orch.stats)
    print(" 历史  :", [(h["id"], h["station"], h["status"], round(h["elapsed"], 1)) for h in agent.orch.history])

    if agent.advisor:
        agent.advisor.stop()


if __name__ == "__main__":
    main()

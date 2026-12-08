"""故障注入：验证 D3 归因链路真的能救场 / 收场。

三个场景：
  stock_shortage  订货量超过库存 → 应当归因为缺料，重排无果后带原因中止
  degrade         把工位要的某一种 SKU 抽干 → 应当降级，把现有货先出库
  device_stuck    把一台可达车冻住 → 应当识别为设备卡滞并重派

用法：python scripts/agent_fault_test.py [场景]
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


def pump(agent, limit: float, speed: float = 4.0, until=None) -> None:
    world = agent.world
    t0 = time.monotonic()
    sub = 1.0 / 60.0
    while world.time < limit:
        world.step(sub)
        agent.orch.tick()
        real = time.monotonic() - t0
        target = world.time / speed
        if target > real:
            time.sleep(min(0.02, target - real))
        if until and until():
            break


def show(agent, title: str) -> None:
    print(f"\n--- {title} ---")
    for d in agent.decisions:
        if d["kind"] == "fault":
            print(
                f"  [{d['t']:6.1f}] {d['order']} 归因={d['cause']} 动作={d['action']} "
                f"conf={d['confidence']:.2f} 理由={d['reason']}"
            )
    for h in agent.orch.history:
        print(f"  结局 {h['id']}: {h['status']} {h.get('reason') or ''} 用时 {h['elapsed']:.1f}s")
    print("  调度:", agent.orch.stats)
    if agent.advisor:
        print("  顾问:", agent.advisor.info()["stats"])


def case_shortage(llm) -> None:
    world = World(seed=7)
    agent = WarehouseAgent(world, llm)
    total = sum(r.stock.get("E", 0) for r in world.racks)
    print(f"仓库 SKU-E 总库存 {total} 件，命令要 30 件（故意超出）")
    agent.orch.submit("取 30 件 SKU-E 送到出库口")
    pump(agent, 420, until=lambda: agent.orch.stats["done"] + agent.orch.stats["failed"] + agent.orch.stats.get("partial", 0) >= 1)
    show(agent, "stock_shortage")


def case_degrade(llm) -> None:
    world = World(seed=7)
    agent = WarehouseAgent(world, llm)
    agent.orch.submit("取 2 件 SKU-A、4 件 SKU-B、4 件 SKU-C 送到出库口")
    agent.orch.submit("取 3 件 SKU-D、3 件 SKU-E 送到出库口")
    # 等计划生成后，把 SKU-C 从所有货架抽干 —— 这笔单注定缺件
    pump(agent, 3)
    for r in world.racks:
        r.stock.pop("C", None)
    print("已抽干所有货架的 SKU-C")
    pump(agent, 260, until=lambda: agent.orch.stats["done"] + agent.orch.stats["failed"] + agent.orch.stats.get("partial", 0) >= 2)
    show(agent, "degrade")


def case_stuck(llm) -> None:
    world = World(seed=7)
    agent = WarehouseAgent(world, llm)
    agent.orch.submit("取 4 件 SKU-A、4 件 SKU-B 送到出库口")
    pump(agent, 2)
    # 冻住一台正在执行的车：清空路径，让它停在原地不动
    victim = next((s for s in world.shuttles if s.phase not in ("idle", "parking")), None)
    if victim is not None:
        print(f"冻住 {victim.id}（{victim.phase}）")
        victim.path = []
        victim.phase = "idle"
    pump(agent, 420, until=lambda: agent.orch.stats["done"] + agent.orch.stats["failed"] + agent.orch.stats.get("partial", 0) >= 1)
    show(agent, "device_stuck")


CASES = {"shortage": case_shortage, "degrade": case_degrade, "stuck": case_stuck}


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("case", nargs="?", default="shortage", choices=list(CASES))
    args = ap.parse_args()

    load_env()
    llm = LLMClient()
    print(f"模型：{llm.model} 可用：{llm.enabled}")
    CASES[args.case](llm if llm.enabled else None)


if __name__ == "__main__":
    main()

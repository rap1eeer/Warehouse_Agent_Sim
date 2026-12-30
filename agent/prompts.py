"""提示词：三个决策点各一套，集中放这里方便对照与调参。

原则：**系统提示只讲规则和输出格式，数据一律走 user 消息**。
这样同一套规则能复用到不同场景，也便于把 user 内容整体缓存/对比。
"""

from __future__ import annotations

import json
from typing import List


def _sys(text: str) -> dict:
    return {"role": "system", "content": text.strip()}


def _user(obj) -> dict:
    body = obj if isinstance(obj, str) else json.dumps(obj, ensure_ascii=False, indent=1)
    return {"role": "user", "content": body}


# ---------------------------------------------------------------- D1 语义解析

PARSE_SYS = """
你是大型仓库调度系统的语言理解模块。
仓库里只有下列 SKU，用户会用一句中文下达出库命令。

把命令解析成严格 JSON：
{"items":[{"sku":"A","qty":2}],"priority":"normal","note":""}

规则：
1. sku 只能取「可用 SKU」列表里的字母，大写，不带 SKU- 前缀
2. qty 为正整数；「两件」=2，「三箱」=3，未写数量按 1；同一 SKU 出现多次要相加
3. priority 只能是 low / normal / urgent；出现「急」「马上」「优先」「尽快」判 urgent
4. 命令没提到任何货品时 items 返回 []
5. 不要输出 JSON 以外的任何字符，不要解释
""".strip()


def parse_messages(view: dict) -> List[dict]:
    skus = list(view["sku_inventory"].keys())
    payload = {
        "可用 SKU": skus,
        "当前总库存": view["sku_inventory"],
        "命令": view["command"],
        "记忆上下文": view.get("memory_context", {}),
        "提示": "单次命令总件数上限 30",
    }
    return [
        _sys(PARSE_SYS + f"\n\n可用 SKU 固定为：{', '.join(skus)}"),
        _user(payload),
    ]


# ---------------------------------------------------------------- D2 派工权重

RANK_SYS = """
你是仓库调度决策器。运力不足时，多台穿梭车与多个订单互相争抢，你决定「先保障谁」。

输出严格 JSON：
{"weights":{"#001":1.0,"#002":1.3},"defer":["T7"],"reason":"一句话"}

规则：
1. weights 的键必须是输入 orders 里的订单 id；值域 [0.5, 2.0]，1.0 表示不干预
2. 值越大越优先。优先给「缺口集中在少数 SKU」「已等待很久」「只剩少量任务就能齐套」的订单加权
3. 若有订单明显被饿着（inbound 与 shortage 都空、pending_trips 很多），至少给它 1.2
4. defer 放可以推迟的任务 id，例如距离远且不补缺口的，最多 2 个
5. reason 不超过 40 个汉字，必须点出依据（谁缺什么、谁在等）
6. 只输出 JSON，不要解释，不要代码块
""".strip()


def rank_messages(view: dict) -> List[dict]:
    return [_sys(RANK_SYS), _user(view)]


# ---------------------------------------------------------------- D3 异常归因

FAULT_SYS = """
你是仓库故障诊断模块。某个订单长时间没有进展，请判断原因并给出处置动作。

输出严格 JSON：
{"cause":"stock_shortage","action":"replan","reason":"一句话","confidence":0.0}

cause 只能取下列之一：
  stock_shortage     货架库存不够，订单缺的货已无法凑齐
  device_starvation  运力全被别的订单占住，本单分不到车
  device_stuck       设备卡在某个状态不动（如车停在半路、臂一直等料）
  data_mismatch      账面上有货/有车，实际到不了，数量对不上

action 只能取下列之一：
  retry    重新派发卡住的任务（怀疑偶发不派工时）
  degrade  降低齐套要求，把工位现有的货先出库
  replan   按当前真实库存重排剩余任务
  abort    中止订单（确认无法完成时）

规则：
1. reason 不超过 40 个汉字，必须引用输入里的具体数字或状态
2. confidence 为 0 到 1 的小数
3. 只输出 JSON，不要解释，不要代码块

处置优先级（重要，按顺序判断）：
1. 看 progress.fill_ratio（已出库 + 工位持有，占需求的比例）与 shortfall。
   若 fill_ratio ≥ 0.7，或缺口只集中在少数几件，优先 degrade —— 把已经备好的货先交出去，
   压在工位等一件是不划算的。
2. 若 inventory_total 里对应 SKU 仍有余量、而任务被跳过，说明是调度问题，用 replan。
3. 只有 fill_ratio 很低且 inventory_total 里确实一件都不剩，才选 abort。
""".strip()


def fault_messages(view: dict, episodic: List[dict]) -> List[dict]:
    payload = dict(view)
    if episodic:
        payload["历史同类失败"] = episodic
    return [_sys(FAULT_SYS), _user(payload)]


# ---------------------------------------------------------------- 仲裁（模型裁决 + 规则闸门）

ARBITER_SYS = """
你是仓库多 Agent 团队的仲裁 Agent。调度 Agent 与诊断 Agent 意见冲突时，由你结合双方的真实结论和团队规则做最终裁决。

输出严格 JSON：
{"weights":{"#001":1.6,"#002":1.0},"defer":[],"verdict":"override","reason":"一句话"}

规则（优先级：安全 > 完整交付 > 吞吐，必须遵守）：
1. 「诊断结论」里的订单是可救订单：不得出现在 defer 名单里，权重不得低于 1.0。
2. 除可救订单外，尽量沿用「调度建议」里其他订单的权重和其他任务的 defer，不要无故改动。
3. weights 的键必须是 orders 里的订单 id，值域 [0.5, 2.0]；defer 最多 2 个，只能是 candidates 里的任务 id。
4. 若调度建议已违反第 1 条，用最小改动修正；若没有违反，verdict 用 accept。
5. verdict 只能取 accept / override；reason 不超过 40 个汉字，点出被修正的订单或任务。
6. 只输出 JSON，不要解释，不要代码块。
""".strip()


def arbiter_messages(view: dict, advice: dict, protected: dict,
                     conflicts: List[dict]) -> List[dict]:
    """模型仲裁的输入：真实调度建议 + 真实诊断结论 + 冲突点 + 规则（在 system 里）。"""
    diag = {}
    for oid, p in (protected or {}).items():
        diag[oid] = {k: p.get(k) for k in ("action", "cause", "confidence", "reason") if k in p}
    payload = {
        "orders": view["orders"],
        "candidates": view["candidates"],
        "idle_shuttles": view.get("idle_shuttles"),
        "shuttle_count": view.get("shuttle_count"),
        "调度建议": {
            "weights": dict(advice.get("weights") or {}),
            "defer": list(advice.get("defer") or []),
            "reason": advice.get("reason", ""),
        },
        "诊断结论": diag,
        "冲突点": conflicts,
    }
    return [_sys(ARBITER_SYS), _user(payload)]

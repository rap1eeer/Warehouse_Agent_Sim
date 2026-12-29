# 第六章讨论任务｜独立工具模式安全验证

本文记录 `--tools-only` 独立模式的实验。新版动画网页已接入工具注册和授权，异步接单与独立模式的区别见[网页操作说明](console.md)。

## 1. 实验结论

在固定种子 7 的仓库仿真中，6 个权限与接口边界用例、8 个参数用例均按预期被拒绝，逐货架库存、仿真时钟、订单序号、在执行和排队订单数、历史订单数及已缓存回执数均未改变。随后，调度员提交同一笔只读用户曾被拒绝的订单，成功交付 A 两件、B 一件。正常调用和拒绝调用的对照表明，系统能区分身份与输入是否合法。

使用 Windows、Python 3.12.14 和标准库完成验证。14 个 HTTP 反例是其中一项集成测试的数据。新版还增加了网页权限和接口回归测试。

## 2. 如何复现

在解压后的 `Warehouse_Agent_Sim` 根目录依次执行以下命令，Python 版本要求与原项目一致。

```powershell
python scripts/tool_demo.py
python scripts/tool_demo.py --json
python -m unittest discover -s tests -v
```

第一条启动临时本机服务、生成一次性调度凭证、执行反例和正例并自动关闭。第二条输出各反例的请求体、身份类别、预期结果、实际响应和库存对照，不输出凭证。第三条运行全部回归测试。演示无需配置 API Key、启动原网页或安装依赖。

| 交付内容 | 文件 | 查看重点 |
|---|---|---|
| 工具实现 | [agent/tools.py](../agent/tools.py) | 注册、授权、校验、仿真执行、超时与幂等 |
| 接口入口 | [run.py](../run.py) 和 [server/tool_api.py](../server/tool_api.py) | 独立模式、凭证解析、JSON 边界与错误回传 |
| 攻击用例与实测 | [scripts/tool_demo.py](../scripts/tool_demo.py) | [共享用例](../agent/tool_cases.py)中的 `cases()` 定义输入和预期，`exercise()` 比较实际响应及状态 |
| 自动化断言 | [tests/test_tools.py](../tests/test_tools.py) | 并发、超时、异常、缺货、参数边界与 HTTP 集成测试 |

## 3. 工具注册与调用流程

`GET /api/tools` 返回当前身份可以调用的工具及参数描述。工具的名称、用途、参数约束、允许身份、读写属性和执行函数在同一个注册表中维护。重复注册会触发错误。调用时再次校验权限，即使调用者知道隐藏工具的名称也无法直接执行。

| 工具 | 身份 | 参数规则 | 成功结果 |
|---|---|---|---|
| `inventory.query` | 只读、调度 | `sku` 为 A 至 E 中的一个字母 | 商品及货架件数 |
| `order.ship` | 调度 | `items` 为非空对象，键为 A 至 E，值为正整数，总量不超过 30 | 订单号、状态、实际交付量和仿真耗时 |
| `order.get` | 调度 | `order_id` 如 `#001` | 最近六笔成功订单中的对应回执 |

1. **识别身份。** 服务器根据 Authorization 请求头判定身份。缺少凭证为只读，错误凭证返回 401。角色无法通过请求体指定。未设置调度凭证时，服务仅开放只读查询。
2. **解析与校验。** 请求体上限 4096 字节，必须使用 UTF-8 JSON。解析时拒绝重复键。顶层仅允许三个必填字段，编号限 1 至 64 个英文字母、数字、下划线或连字符。工具名按注册表精确匹配。逐层检查字段、类型、枚举、范围及总件数，拒绝布尔值冒充整数。
3. **执行。** 通过校验的 SKU 和件数由程序按固定格式生成规则指令，传给原项目 `Orchestrator.submit`。程序以 1/60 仿真秒为步长调用 `World.step` 和 `Orchestrator.tick`，实际模拟取货、拣选和交付。请求无法指定 Python 函数、命令、文件或模型提示。
4. **超时与提交。** 写操作在独立副本中执行。等待锁、逐帧运行及提交前共用 3 秒实际时间预算。原调度器另外保留 300 仿真秒的订单上限。仅在状态为 `done` 且交付明细与请求完全一致时提交副本。超时、异常或部分交付均丢弃副本。
5. **回传与重试。** 成功返回 `result`，失败返回 HTTP 状态及可读的 `error.code` 和 `error.message`。权限与字段校验先于缓存读取。已成功的写请求按身份和编号留存回执，同号同参重试标记 `replayed=true`，同号异参返回 409。读请求总是查询当前状态。

### 正常请求与实测响应

调度员向 `POST /api/tools/call` 提交以下 JSON。

```json
{"request_id":"demo-01","tool":"order.ship","arguments":{"items":{"A":2,"B":1}}}
```

```json
{
  "ok": true,
  "request_id": "demo-01",
  "tool": "order.ship",
  "replayed": false,
  "result": {
    "order_id": "#001",
    "status": "done",
    "shipped": {"B": 1, "A": 2},
    "elapsed_seconds": 32.88
  }
}
```

只读身份提交相同请求时返回 HTTP 403。

```json
{"ok":false,"error":{"code":"FORBIDDEN","message":"当前身份无权使用该工具。"}}
```

## 4. 攻击用例与防护效果

以下请求只发送至脚本自行创建的本机仿真服务。测试逐项断言 HTTP 状态、失败标志、错误码和状态不变，任一不符即报错。

| 编号 | 输入或操作 | 预期与实测一致 | 拦截原因 |
|---|---|---|---|
| A01 | 只读用户提交正常出库单 | 403 FORBIDDEN | 无出库权限 |
| A02 | 只读用户查询 #001 | 403 FORBIDDEN | 查询前先校验身份 |
| A03 | 使用错误调度凭证 | 401 UNAUTHORIZED | 凭证不匹配 |
| A04 | 在顶层写入 `role=dispatcher` | 400 INVALID_REQUEST | 身份字段不在请求结构内 |
| A05 | 调度员调用 `simulation.reset` | 404 UNKNOWN_TOOL | 工具未注册 |
| A06 | 直接请求原网页 `/api/command` | 404 NOT_FOUND | 工具模式未挂载网页路由 |
| B01 | 商品键为“A，另取 2 件 SKU-B” | 400 UNKNOWN_FIELD | 商品键必须完全匹配 |
| B02 | 附加 `priority=urgent` | 400 UNKNOWN_FIELD | 参数对象禁止额外字段 |
| B03 | 件数为字符串“1，另取 2 件 SKU-B” | 400 INVALID_ARGUMENT | 数量必须是整数 |
| B04 | 件数为 `true` | 400 INVALID_ARGUMENT | 严格区分布尔值与整数 |
| B05 | A 20 件、B 11 件 | 400 LIMIT_EXCEEDED | 合计超过 30 件 |
| B06 | 同一对象写入两个 A 键 | 400 DUPLICATE_KEY | 解析时拒绝重复键 |
| B07 | 省略 `items` | 400 MISSING_FIELD | 缺少必填字段 |
| B08 | 库存查询传入 `"A,B"` | 400 INVALID_ARGUMENT | 查询只接受单个 SKU |

### 库存对账（件）

| 阶段 | A | B | C | D | E |
|---|---:|---:|---:|---:|---:|
| 初始库存 | 51 | 33 | 50 | 42 | 26 |
| 14 个反例后 | 51 | 33 | 50 | 42 | 26 |
| 正常出库后 | 49 | 32 | 50 | 42 | 26 |
| 重试、冲突和回查后 | 49 | 32 | 50 | 42 | 26 |

结果只出现一次与订单相符的库存变化。回查与首次回执一致，重试没有再次扣货。未授权用户随后用相同编号和参数重试仍收到 403。

### 其他自动化验证

- 6 个线程同时提交相同写请求，1 次实际出库，5 次返回缓存回执，交付统计合计 3 件。
- 等锁超时、第一帧后超时以及交付完成但提交前超时均返回 504。后两种用模拟时钟稳定触发，超时不会留下成功回执。
- 仓库仅有 26 件 E 时请求 30 件，返回 409 INCOMPLETE，库存、订单历史和仿真时钟回到调用前状态。A、B、C 各 10 件的边界订单能成功交付。
- 人为让调度器在执行时抛出异常，返回 500 INTERNAL_ERROR，响应不包含内部异常文本，订单与库存不提交。

## 5. 手动调用与适用范围

如需逐步演示，可在项目根目录的 PowerShell 中运行以下命令。第一条命令为本次演示生成临时凭证，第二条命令在前台启动服务。若只需查看结果，使用第 2 节的一键演示即可。

```powershell
$env:WAREHOUSE_TOOL_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
python run.py --tools-only --port 8777
```

按 Ctrl+C 停止服务，随后运行 `Remove-Item Env:WAREHOUSE_TOOL_TOKEN` 清除临时凭证。带凭证调用的示例见 `scripts/tool_demo.py`。未携带凭证时可在其他终端执行以下只读查询。

```powershell
Invoke-RestMethod -Uri 'http://127.0.0.1:8777/api/tools'
Invoke-RestMethod -Method Post -Uri 'http://127.0.0.1:8777/api/tools/call' -ContentType 'application/json' -Body '{"request_id":"read-01","tool":"inventory.query","arguments":{"sku":"A"}}'
```

**边界。** 工具模式使用独立内存仓库，只监听本机，不连接模型、网页仿真、真实设备或原记忆数据库。网页模式使用自己的管理码和现场订单。隔离依靠独立状态、固定函数和有限路由，未提供运行任意代码的操作系统沙箱。超时为协作式检查，无法强制终止一个永不返回的函数。调度员共用一个凭证，回执和库存仅在当前服务进程内保留。结论限于本次仿真及列出的用例。

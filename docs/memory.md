# 三级记忆：从运行到观察

## 先运行

在解压后的项目根目录打开 PowerShell，执行：

```powershell
python run.py --no-llm
```

打开 http://127.0.0.1:8777/memory ，输入“取 2 件 SKU-A 和 1 件 SKU-B”。
观察台会推进仿真，可单独使用；也可打开主页面看设备动画。Ctrl+C 正常退出。
填好 `.env` 后运行 `python run.py` 即可接模型。学习存储流程无需 API。

## 按一次订单观察变化

1. 下发订单：短时区出现 `demand / shipped / remaining / tasks / repairs`。
   这些字段从同一份订单对象生成，不再维护两份可能不同步的业务状态。
2. 每秒展开短时区：`shipped`、缺口、最近观察发生变化。每帧不写SQLite。
3. 等待订单完成，或无模型模式点击“快进30秒”：短时订单消失，长时区增加一条结果。
4. 展开历史：查看 `demand`、`shipped`、`confirmed_cause`、`diagnosis`、`repairs`、`elapsed_sim_s`。
5. 点击“重开仿真，保留历史”：`run_id` 变化，历史仍存在。再次输入同样订单，展开上下文预览，检查引用的 `episode_ids`。
6. 同配置同需求有3笔无修复成功结果后，超长期区出现 `candidate`。后续至少2笔留出验证达标才变为 `validated`。
7. 再下相同订单：短时记录的 `duration_reference.source` 变为 `validated_strategy`，显示历史学得的周期参考。
   模型版的派工/诊断上下文也会带上匹配的已验证经验。

每次重开都是新的运行；相同配置保持同一 `scope_id`，所以编号都为 #001 的订单也不会互相覆盖。
重开时尚未结束的订单归档为 `interrupted`，不会成为耗时经验的训练样本。

## 一键重复实验

```powershell
python scripts/memory_demo.py
```

脚本不调用模型，在5个独立运行中完成相同订单，使用新建的 `data/demo_日期时间.sqlite3`。
输出前三笔训练、后两笔验证的误差，以及第6次启动后的检索结果。复制最后打印的启动命令，
即可在观察台展开这份演示数据。原有默认数据库不受影响。

## 与课件设计的关系

完整的三级定义、两张课堂截图和存储选择说明见 [设计说明](design.md)。
RAM/数据库是存储位置；短时/长时/超长期是用途和生命周期。

## 内存、数据库、模型输入的边界

| 数据 | 位置 | 生命周期 |
|---|---|---|
| 坐标、库存、设备阶段 | World对象 / RAM | 当前仿真 |
| 当前订单与最近两帧 | 短时记忆 / RAM | 订单结束释放 |
| 稳定规则、布局、设备配置 | knowledge / SQLite | 随版本保留 |
| 终态订单摘要、模型归因与实际动作 | episodes / SQLite | 跨运行保留 |
| 经验条件、证据、验证结果、版本 | strategies / SQLite | 按配置检索；不合格版本不启用 |
| 写入、经验更新、模型上下文来源 | memory_events / SQLite | 审计记录 |
| 本次精选上下文与预览 | RAM的有界队列 | 最近12次 |

默认文件：`data/agent_memory.sqlite3`。不需要安装数据库软件；Python内置的sqlite3即可读写。
Python字典经 `json.dumps()` 转成JSON字符串写入TEXT列，读取时 `json.loads()` 转回字典。
经常筛选的状态、版本、ID独立成列；时长是REAL、计数是INTEGER。

```text
knowledge: scope_id TEXT + fact_key TEXT（联合主键）, value_json TEXT, source TEXT, created_at TEXT
episodes: episode_id TEXT（主键）, run_id/order_id/scope_id/status TEXT,
          demand_json/shipped_json/diagnosis_json/repairs_json/trip_samples_json/evidence_json TEXT,
          confirmed_cause/reason TEXT, elapsed_sim_s REAL, task_count/delivery_trips INTEGER, created_at TEXT
strategies: strategy_id TEXT + version INTEGER（联合主键）, scope_id/kind/status TEXT,
            conditions_json/advice_json/evidence_ids_json/validation_json TEXT,
            support_count INTEGER, created_at TEXT
memory_events: event_id INTEGER（主键）, run_id/scope_id/kind/details_json/created_at TEXT
```

时间戳为UTC ISO 8601，`elapsed_sim_s` 为仿真秒；二者用途不同。
每次成功归档、同次归档引起的经验版本更新和审计事件放在一个事务中。
同一run_id/order_id重复关闭不会重复插入。旧经验版本保留，不用覆盖抹去证据。
可使用任意SQLite查看器打开数据库；只读检查也可在项目目录运行：

```powershell
python -c "import sqlite3; c=sqlite3.connect('file:data/agent_memory.sqlite3?mode=ro',uri=True); print(c.execute('SELECT run_id,order_id,status,elapsed_sim_s FROM episodes ORDER BY rowid DESC LIMIT 10').fetchall()); c.close()"
```

## 数据实际经过哪些代码

```text
页面命令 → Engine.command → Orchestrator.submit/_start
    → WarehouseAgent.bind → MemoryStack.bind（订单引用，短时预览）
World.step + Orchestrator.tick → 更新同一份订单和世界；最近两帧留在RAM
出库/失败/重开 → WarehouseAgent.close → record_episode → MemoryStore.save_episode
    → SQLite episodes + memory_events → consolidate → strategies新版本 → drop释放短时
下一单 → 按scope/商品/数量检索最多3条历史与2条已验证经验
    → MemoryStack.context → prompts → messages中的JSON文本 → LLMClient
```

`parse` 带稳定规则；`rank` 带当前订单、相关历史和已验证耗时参考；`fault` 优先取相关失败记录。
每个订单的上下文上限按字符控制为12000，低排名历史优先移除；它不是token数保证。
记录区分 preview（尚未发模型）、prepared（准备中）、not_queued（节流拒绝）、
queued_for_llm（已入队）与 synchronous_llm_call（同步调用输入）。入队不代表请求成功或建议被采纳。
实时库存继续从World读取；历史中的库存/原因不能取代当前观察。

## 验证范围与已知边界

```powershell
python -m unittest discover -s tests -v
```

测试覆盖真实出库、重启持久化、重复订单编号、幂等归档、重开中断、版本隔离、
短时无每帧数据库写入、留出验证、坏经验不激活、模型输入接线和HTTP接口。
离线回归测试使用本地模型替身，不消耗API。另已完成真实API对照，结果和局限见 [实验说明](experiments.md)。

本版超长期经验仅实现**相同配置与同商品数量的订单耗时估计**；前三笔拟合均值，
后续至少两笔验证MAE相对90秒冷启动基线改善10%。后来样本若不再达标，最新版本退役。
这能验证持久化→归纳→验证→复用链路；固定种子演示不等于跨布局泛化，也不证明出库成功率提高。
参考耗时不改变300秒硬超时、库存和容量。候选不进入实际建议输入。
当前不做向量库、自动学习任意调度代码、每帧轨迹保存或任务断点续跑。
知识/历史只在当前scope可见。版本变更保留旧记录，但不自动迁移旧经验。
第一版保留审计和所有历史；尚未提供保留期清理界面。不要向记忆记录写入API Key。

## 在VS Code中看数据库

先运行一次程序，再展开 `data` 文件夹。SQLite是二进制文件，用普通文本编辑器打开会显示不可读内容。
可以安装 [SQLite Viewer](https://marketplace.visualstudio.com/items?itemName=qwtel.sqlite-viewer)，然后选择用该查看器打开数据库。
查看器以只读、缓存方式浏览；程序写入新记录后可能需要刷新或重新打开文件。

分享版没有发送者的数据库。普通运行会创建默认库；`memory_demo.py`会创建单独的演示库。
`examples/experiments/`里的汇总是JSON/HTML报告，不是任务记忆数据库。

## 分享版与原始数据

本地API配置、历史库和原始模型轨迹不随分享包分发。接收者从空记忆开始运行。
随包只保留脱敏实验数值，实验页面也可以在没有私有`data`目录时展示这些汇总。

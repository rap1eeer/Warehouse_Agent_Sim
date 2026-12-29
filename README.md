# 仓库调度 Agent：2D 仿真、三级记忆与多 Agent 协同

**第六章讨论任务｜网页工具注册与权限管理　·　第七章讨论任务｜反思实验　·　第八章讨论任务｜多 Agent 协同**

使用本机 Python 3.12+ 运行 `python run.py --no-llm`。默认使用课堂演示密码。在网页右上角点「普通用户 · 切换」解锁调度员。见[网页操作与防护验证](docs/console.md)。

在项目根目录运行 `python scripts/tool_demo.py`，即可查看 14 个反例、一次正常出库和重复请求验证。无需配置模型或手动启动网页。
多 Agent 版用 `python run.py --multi-agent` 启动（需在 `.env` 配好模型）；不调 API 的协议演示见 `python scripts/team_demo.py`，见[多 Agent 协同](docs/team.md)。
反思实验（第七章讨论题）用 `python scripts/reflect_experiment.py` 复现，见[反思实验](docs/reflect.md)。
完整的[实现说明、攻击用例和防护验证](docs/tool_safety.md)包含复现命令和实测数据。独立工具模式使用 `python run.py --tools-only`，与下文的网页模式分开运行。

输入“取 2 件 SKU-A 和 1 件 SKU-B”，程序拆分取货任务，安排穿梭车、机械臂和人形机器人完成出库，并在网页展示过程。本项目用于教学和实验，设备都是软件模拟对象。

## 1. 先运行

建议使用 **Python 3.12+ 和现代浏览器**。仅使用 Python 标准库，不需要 pip 安装，也不需要单独安装数据库服务。

1. 进入包含 `run.py` 的仓库目录。
2. 在该目录打开终端，执行：

```powershell
python --version
python run.py --no-llm
```

程序会自动打开浏览器。没有自动打开时访问：

| 页面 | 地址 | 用途 |
|---|---|---|
| 仓库动画 | http://127.0.0.1:8777/ | 下发订单、查看设备和进度 |
| 调度员库存统计 | http://127.0.0.1:8777/#inventory | 查看各商品的可下单量、流转情况和货架分布，直接加单 |
| 记忆观察台 | http://127.0.0.1:8777/memory | 查看RAM、数据库、经验和本次上下文 |
| 实验结果 | http://127.0.0.1:8777/experiments | 查看随包提供的脱敏实验汇总 |

运行时保持终端开启，按 **Ctrl+C** 停止。端口被占用时执行 `python run.py --no-llm --port 8888`，页面端口也改为8888。

在“新建出库单”中点“简单单”会填入 2 件 A 和 1 件 B。点“提交出库单”才会发出请求。普通用户可验证拦截并保留清单，解锁调度员后可调整数量再提交。也可切换到“文字”输入以下指令。

```text
取 2 件 SKU-A 和 1 件 SKU-B 送到出库口
```

支持 SKU-A 至 SKU-E，单次最多 30 件。单笔超过 6 件且两站空闲时可双站并行，短时间内同时提交两单则各用一站。没有空位时排队。暂停和倍速按钮在仿真画面左下角。调度员点击“库存统计”可查看已扣除预留和排队需求的可下单量。点击商品名称查看货架，点击“＋”加入当前清单。

在「入库补货」选择商品与件数并提交，橙色穿梭车将货物从收货口送到货架。上架后才增加库存。出库和入库草稿独立。在「调度详情」查看任务分配、设备状态和日志。网页的「攻击测试」包括 16 项反例与 1 个正常对照，详见[验收说明](docs/验收与防护说明.md)。

## 2. 接入大模型（可选）

纯规则模式可以完成正常出库和记忆存储。需要模型参与时：

```powershell
# 已经有.env时保留原文件
if (-not (Test-Path .env)) { Copy-Item .env.example .env }
```

编辑 `.env`，填写接收者自己的API Key：

```dotenv
LLM_BASE_URL=https://api.deepseek.com/v1
LLM_API_KEY=
LLM_MODEL=deepseek-chat
LLM_TIMEOUT=20
```

然后运行 `python run.py`。其他OpenAI兼容服务需要同时修改地址和模型名。
真实API调用可能产生服务商费用；使用 `--no-llm` 会屏蔽项目Key及备用 `OPENAI_API_KEY`。
真实环境变量优先于 `.env`。如果填好配置却没有生效，先检查终端中的同名环境变量。

| 决策 | 触发条件 | 模型输出 | 执行边界 |
|---|---|---|---|
| D1 理解订单 | 收到命令 | SKU、数量、优先级 | 白名单与数量检查，失败时退回规则 |
| D2 派工建议 | 待派任务多于空闲车 | 订单权重、暂缓任务 | 校验订单/任务编号和权重范围 |
| D3 异常诊断 | 连续无进展至少10仿真秒，且执行器确认没有继续交付路径 | 重试、重规划、部分交付或中止建议 | 校验枚举；低置信度中止需要连续同因 |

模型提供建议，库存、路径、设备状态和交付结算由代码计算。设备正常运输超过10秒不会仅因此触发D3。

## 3. 多 Agent 协同（第八章讨论）

单 Agent 是「一个大脑戴三顶帽子」：D1/D2/D3 共用一个上下文、一个工作线程。第八章讨论的三个问题——
拆几个角色、哪两个容易冲突、如何证明收益来自协作——在本项目里这样落地：

| 角色 | 职责 | 目标 | 对应决策 |
|---|---|---|---|
| 接单 Agent `intake` | 一句话 → 结构化需求；校验白名单/件数 | 承诺边界 | D1（同步） |
| 调度 Agent `dispatcher` | 运力不足时给订单权重、点名延后任务 | 全局吞吐/公平 | D2（异步） |
| 诊断 Agent `diagnostician` | 订单停滞时定因、给 retry/replan/degrade/abort | 单笔完整交付 | D3（异步） |
| 仲裁 Agent `arbiter`（规则，不调模型） | 校验建议、裁决冲突、执行终止条件 | 系统一致性 | — |

**各角色独立上下文 + 独立工作线程**：`perceive` 本来就按决策点裁剪视图；`Team` 再给每个角色一张角色卡、一个队列和线程，D2 与 D3 可在各自线程并行，慢诊断不会堵住派工。

**最容易冲突的两个角色：调度 Agent vs 诊断 Agent。** 诊断判定某单「可救」（retry/replan）后，调度仍可能为了先保快完成的单把这单任务放进 `defer` 或压低权重——这是「全局吞吐 vs 单笔完整交付」的结构性对立。仲裁规则：**安全 > 完整交付 > 吞吐**——受保护订单的任务不得 defer、权重不得低于 1.0；一旦违反，仲裁覆盖调度建议，并在消息总线上留下 challenge + verdict。

**通信协议（结构化，不自由聊天）**：每条消息是 `Message` 信封（sender / recipient / performative / topic / subject / round / payload / confidence）。`performative` 只允许 propose / challenge / verdict / inform；`topic` 只允许 d1.parse / d2.dispatch / d3.diagnose / conflict / budget。黑板 `Blackboard` 保存最近 240 条消息、受保护订单和上一轮派工建议。

**终止条件（四道）**：① 异步结果 TTL（默认 6 s，超时作废）；② 冲突仲裁轮次上限（2 轮，超过回退保守规则）；③ 模型调用预算（默认 150 次，用尽后广播 budget 并全部回退规则）；④ `wait_idle()` 仅作实验屏障，生产不阻塞仿真。订单级 300 s 硬超时与修复 >3 次止损仍在 Orchestrator，不在这里重复。

```bash
python run.py --multi-agent        # 多 Agent 版（需要 .env 配置）
python scripts/team_demo.py        # 不调 API，演示角色/消息/冲突/预算终止
python scripts/team_experiment.py  # 真实 API 对照：协作 vs 调用次数
```

`--multi-agent` 打开后，`/api/state` 的 `agent.team` 会带出角色统计、消息、受保护订单与预算；默认仍为单 Agent，二者构成天然对照。

### 证明「收益来自协作而非调用次数」的实验

同一场景、同一模型，控制调用次数：

| 臂 | 说明 | 调用数 |
|---|---|---:|
| `single` | 单 Agent：D2 + D3 各 1 次，无角色分工/无仲裁 | 2 |
| `single_more` | 单 Agent：D2 连问 3 次投票 + D3 1 次，检验「多调几次」 | 4 |
| `team_nocomm` | 多 Agent 角色分工，但关掉黑板/仲裁（`collaborate=False`） | 2 |
| `team` | 多 Agent 角色分工 + 黑板/仲裁 | 2 |

场景：两单争 1 台空闲车；调度倾向先保快完成的 `#001`，诊断判定 `#002` 只是被饿死、可救。金标准：可救订单不得被延后、权重不得低于 1.0。实测（`deepseek-chat`，单场景小样本）：

| 臂 | 调用 | token | `defer` | `#002` 权重 | 达标 |
|---|---:|---:|---|---:|---|
| single | 2 | 1861 | `['T5']` | 1.3 | ✗ |
| single_more | 4 | 3696 | `['T5']` | 1.3 | ✗ |
| team_nocomm | 2 | 1965 | `['T5']` | 1.3 | ✗ |
| **team** | **2** | **2024** | `[]` | 1.3 | **✓** |

解读：把单 Agent 的调用从 2 提到 4 次仍不达标；同为 2 次调用，只有开启协作的 `team` 把可救订单从延后名单里拿掉。注意这是单场景小样本的机制验证，不是统计结论；正式实验要按场景×种子重复、配对检验，并同时报成本（多 Agent 通常提升质量而不降成本）。

> 设计细节、边界与消融开关见 [docs/team.md](docs/team.md)。

## 4. 三级记忆的设计

设计遵循两张课堂截图：当前任务的短时上下文、跨轮次事实知识、跨任务经验策略；存储介质按照信息形态选择。

| 层级 | 本项目内容 | 存放位置 | 生命周期 |
|---|---|---|---|
| 短时/工作记忆 | 当前目标、计划、交付进度、修复记录、最近两帧 | Python内存 | 订单结束释放 |
| 长时记忆 | 版本化规则和布局、历史订单的结果与证据 | SQLite | 跨运行保留，按配置版本隔离 |
| 超长期记忆 | 同配置、同需求的经过验证的耗时经验 | SQLite | 保留证据和版本；仅启用validated版本 |

**记忆层级表示用途和保留范围，内存/数据库表示存储位置。** 把一份当前任务状态写入数据库，并不使它自动成为跨任务经验。

- [完整设计：两张截图、三级定义、存储选择与数据格式](docs/design.md)
- [按订单观察数据变化、查看数据库和代码调用链](docs/memory.md)

## 5. 不用API也能演示记忆变化

```powershell
python scripts/memory_demo.py
```

脚本新建独立数据库，依次执行5次同配置订单：前3笔形成耗时候选，后续至少2笔验证；最后再次启动检索。脚本会打印使用该数据库打开观察台的命令。

第一版超长期经验限于**耗时估计**：相对90秒冷启动基线，留出验证平均绝对误差降低至少10%才启用。它不改变库存、容量或300秒订单硬超时。

正常运行的数据库默认位于 `data/agent_memory.sqlite3`，首次启动自动创建。分享包不携带发送者的数据库和订单记录。

## 6. 已完成的实验与结论

随包提供脱敏汇总，可直接在 `/experiments` 查看。原始请求和训练库未分发。

- 受控对照：2个环境 × 3种场景 × 3组，共18次评估。
- 真实异步复核：2个环境的竞争场景 × 3组，共6次评估。
- 记忆改善了同环境估时准确度；尚不能证明稳定改善出库效率，且会增加输入token。
- 固定种子、小样本和同环境训练存在局限，不能据此宣称跨仓库泛化。
- 反思对照（第七章）：同一类现场跑 4 轮，不复盘 / 只兜底 / 复盘三种做法；兜底把达标从 0/4 变 4/4，复盘再省 37.5% 调用与 39.6% token（机制验证，非统计结论）。

[实验方法、数值、限制及复现命令](docs/experiments.md)

## 7. 离线测试

```powershell
python -m unittest discover -s tests -v
```

测试使用本地替身和本机HTTP，不需要填写Key，不调用真实模型API。包括出库、排队、重启持久化、留出验证、版本隔离、API调用预算、报告和分享包边界，以及多 Agent 的角色分工、冲突仲裁、预算终止与消融对照。

## 8. 目录与阅读顺序

```text
run.py                         启动、参数和配置加载
server/app.py                  本机HTTP服务及页面/API
agent/orchestrator.py          接单、规划、派设备、结算
sim/world.py                   仓库数据、设备状态机、每步推进
sim/nav.py                     A*路径搜索
agent/agent.py                 串联观察、模型建议和执行
agent/team.py                  多 Agent 协同：角色/黑板/仲裁/终止条件
agent/memory.py                三级记忆与上下文装配
agent/storage.py               SQLite表、归档和经验验证
agent/llm.py                   真实API、缓存和调用计数
agent/prompts.py               三个决策点的提示词
web/                           动画、记忆和实验页面
scripts/                       演示、实验（含 team_demo / team_experiment / reflect_experiment）、离线分析、分享打包
examples/experiments/           随包公开的脱敏数值汇总
tests/                         离线回归测试
docs/                          设计、操作、实验及分享说明
.env.example                   空Key配置模板
```

初学者先读 `run.py`，再沿 `submit → _plan_tasks → _assign_shuttles → _delivered` 看一笔订单；随后阅读三级记忆文档。

## 9. 参数与接口

```powershell
python run.py --no-llm --no-open
python run.py --memory-db data/custom.sqlite3
python run.py --no-llm --no-memory
python run.py --speed 2
```

`--no-memory` 仍保留当前任务状态，历史只在进程内用于观察，不写入磁盘且不带入模型上下文。

| 接口 | 用途 |
|---|---|
| GET /api/state | 推进仿真并取现场状态 |
| POST /api/command | 调度员下单，使用 Authorization Bearer 管理码。请求示例 `{"text":"取 2 件 SKU-A"}` |
| POST /api/control | 暂停/倍速：`{"paused":true,"speed":2}` |
| POST /api/reset | 调度员使用空 JSON 对象结束当前仿真，保留数据库历史 |
| GET /api/memory | 查看三级记忆和上下文记录 |
| GET /api/experiments | 本地实验和公开汇总索引 |
| GET /api/warp?seconds=30 | 调度员调试快进，无模型演示时使用 |

`--multi-agent` 时 `/api/state` 的 `agent.team` 额外返回角色统计、消息总线、受保护订单与预算；工具注册与权限接口见 [网页操作指南](docs/console.md)。

## 10. 版本范围与分享

本项目是教学演示和实验原型。多 Agent 协同仅覆盖接单/调度/诊断三个决策点与规则仲裁，不是通用多 Agent 框架；协作结论来自小样本机制验证。没有真实机器人接入、任务断点续跑、历史清理界面或任意调度策略自动学习。
正常退出/重开会把未完成订单归档为 `interrupted`；强制终止可能丢失未归档的当前任务。
服务只监听本机地址。不要把带Key的 `.env`、运行数据库或原始请求直接发给他人。

网页仅接受完整匹配的 SKU 取货指令。工具调用与管理接口、授权方式及示例见 [网页操作指南](docs/console.md)。

本分享版已排除个人配置、本地数据库、原始请求、Git历史、缓存及旧设计文稿；保留空模板、代码、测试、设计截图和脱敏汇总。
来源见 [NOTICE](NOTICE.md)，重新打包见 [分享与隐私说明](docs/sharing.md)。

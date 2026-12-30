# 来源与设计参考

- 原始项目：https://github.com/rap1eeer/Warehouse_Agent_Sim
- 本版本在原始仓库仿真基础上增加三级记忆、SQLite持久化、可观察上下文、独立样本验证和真实API对照实验。
- 在此基础上增加多 Agent 协同层（接单/调度/诊断三角色 + 模型仲裁/规则闸门、消息总线、预算与 TTL 终止条件），见 `docs/team.md`。
- `docs/assets/memory_hierarchy.png`、`docs/assets/storage_media.png` 为使用者提供的课堂课件截图，分别对应“记忆的三级结构”和“存储介质怎么选”，作为本版本的设计参考。具体实现和限制见 `docs/design.md`。
- `examples/experiments/` 仅为本次实验的脱敏数值汇总，保留原有样本量和局限，不包含个人配置、数据库或原始模型请求。

# 文档约定

修改已有文案或链接时，读取仓库根 `AGENTS.md` 和相关页面。新增、重写页面或修改机制说明时，按[文档维护指南](develop-guides/documentation-guidelines.md)选择页面、核对源码和安排章节。

- 教程放在 `intro/`，配置和运维参考放在 `advanced/`，Agent 配置与扩展放在 `agents/`，运行机制放在 `mechanisms/`。架构边界见根 `ARCHITECTURE.md`。每个事实保留一处完整说明，其他页面使用相对链接。
- 决策、事故、发布事实和计划分别属于 decisions、postmortems、changelog 和 roadmap。新增正式页面要更新 `.vitepress/config.mts`；移动页面要修复入站链接。内部指令、决策和事故记录按需引用。
- 示例使用占位凭据、保留域名和虚构 ID。不得写入真实账号、密钥、用户数据或本地绝对路径。
- 按[本地验证表](develop-guides/testing-guidelines.md#本地验证与-ci)检查链接并构建文档。涉及权限、状态、默认值或失败行为时核对实现。修复链接时保留现有检查范围。
- 工程契约检查限制各层 AGENTS 的字符数。超限先移走专题说明；确需调整预算时同步更新决策与检查器。

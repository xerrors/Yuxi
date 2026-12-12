# Yuxi Agent 开发约定

Yuxi 是基于 LangGraph、FastAPI、Vue 和多种持久化服务构建的知识库与多智能体平台。Docker Compose 是开发拓扑的事实来源。用符号搜索确认模块的真实实现。

## 按任务范围加载

- 始终以本文件为准；修改 `backend/`、`frontend/` 或 `docs/` 时，同时读取该子树的 `AGENTS.md`。子树规则只补充本目录，不复制回根文件。
- 改一个文案、修一个小 bug、机械重命名或等价清理：只读根与适用子树指令及直接相关源码或文档；架构和开发指南按下一条的任务条件加载。
- 跨模块设计或实现、改变状态/权限/持久化/外部副作用，或需要选择架构方案：先读 [ARCHITECTURE.md](ARCHITECTURE.md)；非平凡变更再读 [Yuxi Spec Loop](docs/develop-guides/spec-loop.md) 和[工程信任系统](docs/develop-guides/engineering-trust.md)，涉及测试时读[测试规范](docs/develop-guides/testing-guidelines.md)。
- 提交或创建 PR 前读取[贡献指南](docs/develop-guides/contributing.md)。只有同时运行多个分支、复用长期数据或处理 Schema 不兼容时，才读取[并行开发环境](docs/develop-guides/parallel-worktree-environments.md)。
- 用户在当前任务中的明确要求优先于本文件。

## 任务与决策

1. 确认用户要得到的结果和验收方式。多步任务列出关键步骤和验证方法。不同解释会改变验收、数据、安全或外部状态时，说明差别并询问用户。
2. 先检查现有实现。改动只覆盖验收所需范围；新增抽象、依赖、兼容路径或配置须有真实用途。公开接口、存量数据和已有部署也算使用者。改变共享接口的承诺时，按[语义边界检查](docs/develop-guides/spec-loop.md#接口复用与语义边界)核对职责、调用方和副作用。
3. 动工前有待裁决的取舍，或需要保留长期决策理由时，新增或更新[决策记录](docs/develop-guides/decisions/README.md)，写清问题、取舍和验证。代码、数据约束和公开契约负责说明当前行为。`docs/vibe/` 只存放本地临时计划。

## 不能破坏的系统事实

- HTTP 路由保持薄；用例流程属于 各业务域的 `services`，持久化查询属于 各业务域的 `repositories`。
- 普通输入先在 PostgreSQL 中持久化 Input 原始消息和 Receipt。消费事务创建正式 Message 并绑定 Turn/Run、附件，提交后才投递 ARQ。Redis 负责投递、短期事件、取消和缓存，不拥有最终业务状态。
- 每次提交拥有独立 Input。同一用户、APP、Agent、Thread 的 follow-up 按 FIFO 单条派发，steer 优先并在消费时合并连续就绪前缀，运行中在安全边界接管。等待回答或审批时禁止普通消息。协作等待由用户 steer 或定向协作消息唤醒，follow-up 仍按 FIFO 排队。取消与转引导只操作指定 pending Input。
- Turn 的最终输出必须来自 result_run_id 指向的顶层 Run；Run 的输出、事件、artifact 和错误绑定同一 Turn/Run，禁止从相邻 Run 猜测结果。
- 非终态 Run 必须有明确执行 Owner、lease/heartbeat 或等价机制，以及崩溃后的可观察结局。
- `/api/system/health` 只表达进程 liveness；接流量前置条件由 `/api/system/ready` 证明，业务正确性仍由真实链路测试证明。
- LangGraph checkpoint 只使用 PostgreSQL；API、worker 与 Agent 不提供本地后端选择或静默降级。
- 权限在后端依赖与 repository 可见性查询处最终执行；前端守卫、prompt、schema omission 和 UI 隐藏不是授权边界。
- 默认部署包含知识库、图谱与评估能力；显式关闭 Knowledge 时，启动、路由、能力发现与 worker 装配保持一致，保留代码和数据。Agent 知识库访问经 MCP，后端复核当前用户权限与会话选择交集。附件 parser 按需加载。
- 沙盒虚拟路径、对象 URL 和宿主机路径不可混用；所有用户路径必须在 owning filesystem boundary 校验。

## 证据规则

- Agent 的完成报告、HTTP 200、日志关键词或 mock 调用次数都不是最终事实；重新读取数据库、文件、对象、DOM 或协议结果。
- 每个新 guard 留一条能恢复目标缺陷的代表负向测试，并在正确原因上失败。相邻输入、替身状态机、重复集成、源码字符串、历史形态和检索效果不再追加，范围见[测试规范的覆盖取舍](docs/develop-guides/testing-guidelines.md#覆盖取舍)。
- 测试从最小相关集合开始，再按风险扩大；不要用 unit 结果替代真实 PostgreSQL、真实 HTTP、worker 或浏览器语义。
- Expected output、snapshot 和 fixture 只能显式更新并审阅；CI 不得一边生成 oracle 一边验证 oracle。
- 实际执行命令、结果和未执行原因写入 PR；未验证不能写成通过。

提交前运行 `git diff --check`，按[测试规范的验证表](docs/develop-guides/testing-guidelines.md#本地验证与-ci)选择检查。涉及多个改动面时合并所需证据。

## 实现与安全

- 不可信输入只在 parser、配置、模型/tool JSON、持久化、worker、process、wire 和用户路径等真实信任边界校验；授权与隔离在产生副作用的 executor/repository fail-closed，直接或替代调用路径都不能绕过。
- 预设条件不成立时显式失败。可选能力可以降级，但必须结构化、可观察，且不把未就绪伪装为成功。
- 新增函数/类使用简洁中文 docstring；注释解释非显然约束、时序、Owner 和安全用法，较长处理段可在段首用一句话概括职责与阶段，不逐行翻译代码。
- 不输出或提交 `.env`、账号、Token、用户数据、运行目录和构建产物。
- 文件以一个换行结尾。

## Review 与交付

按[贡献指南的审阅条件](docs/develop-guides/contributing.md#_5-提交前-review)判断是否需要独立审阅。使用中文 Conventional Commit。PR 写清改动、验证结果及尚存风险；高风险变更附反例和独立审阅结论；有决策记录时附链接。

---

除此之外，如果存在 `.yuxi/AGENTS.md`，请阅读该文件。

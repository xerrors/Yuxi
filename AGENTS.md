# Yuxi Agent 开发约定

Yuxi 是知识库与多智能体平台。开发环境以 Docker Compose 为准。用户对本次任务的明确要求优先。

## 任务与决策

- 修改 `backend/`、`frontend/` 或 `docs/` 时，读取对应目录的 `AGENTS.md`。若存在 `.yuxi/AGENTS.md`，也要读取。局部修复只看相关实现、文档和测试。多分支并行运行、复用长期数据或处理不兼容的数据库结构时，查阅[并行开发环境](docs/develop-guides/parallel-worktree-environments.md)。
- 从用户操作出发，确认预期结果，查找实际入口。只改解决问题所需的部分。不同理解会影响验收、数据、安全或外部操作时，说明差别并询问用户。
- 跨模块、架构、状态、权限、持久化或外部操作变更，查阅[架构](ARCHITECTURE.md)相关章节和[业务机制](docs/mechanisms/index.md)。共享接口要核对[调用方与行为](docs/develop-guides/spec-loop.md#接口复用与语义边界)，兼顾存量数据、公开接口和已有部署。
- 普通修复写在 PR。重要取舍需要维护者裁决或值得长期保留理由时，写[决策记录](docs/develop-guides/decisions/README.md)。工作流程见 [Spec Loop](docs/develop-guides/spec-loop.md)。

## 系统约束

- 保持第三方依赖原样。禁止提交依赖补丁、修改依赖源码或编译产物，也不得用安装脚本或构建插件改写依赖。优先使用公开接口、配置、组件封装和样式覆盖。仍有缺口时，评估上游修复、升级或替换依赖。

- PostgreSQL 保存业务状态和 LangGraph checkpoint。每条普通输入有独立的 Input 和 Receipt。消费事务创建正式消息、绑定 Turn、Run 和附件，提交后才投递 ARQ。
- 遵守[输入队列](docs/mechanisms/agent-request-queue.md)的顺序、等待和取消规则。运行中的 Run 必须有唯一的执行者、租约和失联处理机制。Turn 最终输出只取 `result_run_id` 指定的顶层 Run。
- 后端在实际读写和执行处检查权限与隔离，校验失败就拒绝。用户路径由文件系统入口校验。沙盒路径、对象 URL 和宿主路径不可混用。
- Knowledge 默认开启。关闭时保持启动、路由、能力发现和 worker 行为一致，保留数据。Agent 经 MCP 访问知识库，后端核对用户权限与会话选择的交集。

## 验证与交付

- 对照[验证表](docs/develop-guides/testing-guidelines.md#本地验证与-ci)选择相关检查，核对数据库、文件、页面或协议结果。新增保护逻辑保留一条能复现故障的反例。预期结果、快照和 fixture 的修改须显式审阅。
- 可以写临时测试脚本。临时脚本不提交，任务结束时删除，并清理本次产生的临时文件。必要的回归测试留在正式测试目录。不得输出或提交 `.env`、凭据、用户数据和运行产物。
- 沿用项目风格。公开接口和有隐含约束的函数、类写简洁中文说明。文件以一个换行结尾。
- 提交使用中文 Conventional Commit。提交前执行 `git diff --check`，遵循[贡献指南](docs/develop-guides/contributing.md)的独立审阅和 PR 要求。高风险变更必须独立审阅。PR 简介和决策简介都要让没读过代码的人看懂问题、改法和影响。

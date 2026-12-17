# 版本变更记录

本页按版本记录新增功能、修复、兼容性变化和升级注意事项。0.8.0 及之后的版本使用独立更新说明，本页保留 v0.7.3 及更早的记录。下表按版本列出升级注意事项；从正式 0.8.0 升级的步骤见[数据库与文件目录](../advanced/deployment.md#_3-数据库与文件目录)，更早版本按对应标签的文档和成套备份处理。

## 版本索引

| 版本 | 升级注意事项 | 详细说明 |
| --- | --- | --- |
| 0.8.1.beta2（已发布候选） | 从正式 0.8.0 升级需要停机，数据库 business 2 → 3、knowledge 保持 2；旧 Skill 激活时附带的通用工具授权取消，需要主动协作时重新选择插件 | [0.8.1 候选更新说明](./releases/0.8.1.md) |
| 0.8.0（最新正式版） | 不提供从 0.7.x 原地升级的程序；外部集成需要改用 Session 协议；新会话默认完全信任工具执行 | [0.8.0 更新说明](./releases/0.8.0.md) |
| v0.7.3（2026-09-09） | 停机迁移数据库 business 2 → 7、knowledge 1 → 2；移除 LITE 模式、内置图表 MCP 和内容安全检查；History 接口契约变化需要前后端同步发布；MinIO 镜像改为本地构建，首次启动需要联网 | [v0.7.3](#v0-7-3-2026-09-09) |
| v0.7.2（2026-09-02） | 从 v0.7.1 或更早版本升级要先成套备份并停机迁移 | [v0.7.2](#v0-7-2-2026-09-02) |
| v0.7.2.beta1（2026-08-23） | 包含不可逆的数据与文件布局迁移，不建议在生产环境运行 | [v0.7.2.beta1](#v0-7-2-beta1-2026-08-23) |
| v0.7.1（2026-07-17） | 沙盒令牌、API Key 归属、Dashboard 权限和 CORS 的破坏性变更要在升级前手工处理 | [v0.7.1](#v0-7-1-2026-07-17) |
| v0.7.0（2026-06-13） | 模型配置、智能体运行时、知识库类型、Skill 权限和用户标识收敛，旧配置不再兼容 | [v0.7.0](#v0-7-0-2026-06-13) |
| v0.6.2（2026-05-22） | 本页未记录破坏性变更 | [v0.6.2](#v0-6-2-2026-05-22) |
| v0.6.1（2026-04-24） | 本页未记录破坏性变更；移除知识库沙盒映射 `/home/gem/kbs`，MCP 配置改为运行时从数据库读取 | [v0.6.1](#v0-6-1-2026-04-24) |
| v0.6.0（2026-04-01） | 本页未记录破坏性变更；内置 Agent reporter 改由 Skills 提供 | [v0.6.0](#v0-6-0-2026-04-01) |
| v0.5 | 本页未记录破坏性变更 | [v0.5](#v0-5) |
| v0.4 | 移除 Chroma 支持和 TogetherAI 模型预设 | [v0.4](#v0-4) |
| v0.3 | 本页未记录破坏性变更 | [v0.3](#v0-3) |

## 条目怎么维护

同一版本的多次更新按功能归并，修复某项功能引入的问题时直接更新原条目。条目先写用户影响、操作变化和验证边界，实现细节只保留升级、排障和贡献时用得上的部分。版本号同步和发布流程见[候选版本与正式发布](./contributing.md#候选版本与正式发布)。

## v0.7.3 (2026-09-09)

以 `v0.7.2` 正式 tag 为基线，新增定时智能体任务和主动上下文压缩，并完善执行审计和后台任务恢复。CLI 沿用 0.1.4，本次不发布新的 CLI 包。决策记录归档至[0.7.3 发布决策变更记录](./decisions/archived/0.7.3/CHANGELOG.md)。

### 升级注意事项

- MCP 仅支持远程 SSE / Streamable HTTP：移除内置 `mcp-server-chart`，历史 stdio 配置停用；新增远程 DeepWiki，默认待管理员启用。引用旧图表 MCP 的自定义角色或 Skill 需调整，见 [MCP 集成](../agents/mcp-integration.md)。
- 数据库一次迁移 business 2 → 7、knowledge 1 → 2，无需经过未发布的中间版本：先停机并成套备份，再运行迁移器，最后协调重启 API 与 worker。停在无 owner 中间态的旧知识文件会被标记为失败，需要显式重试。操作见[生产部署与升级](../advanced/deployment.md)。
- 移除 LITE 模式，原 LITE 实例须补齐知识库、图谱和评估的完整拓扑资源。
- Sandbox 默认使用 `core` 规格；网页自动化须配置 `SANDBOX_RUNTIME_PROFILE=browser`，需要 Jupyter、code-server 等完整服务时用 `full`。
- 移除内置内容安全检查及其配置入口，需要内容审核的部署须自行接入。
- 默认对话模型和快速响应模型改为硅基流动 `deepseek-ai/DeepSeek-V4-Flash`，管理员已保存的模型选择保持优先。
- History 接口独立返回 `runs`，移除消息上的 `run_started_at` / `run_finished_at`；外部客户端须通过消息的 `run_id` 读取对应 Run 的 `timing`，前后端需同步发布。契约见[线程阅读数据](../mechanisms/agent-runtime.md#线程阅读数据)。
- MinIO 镜像改为本地构建，首次 `docker compose up` 需要联网下载二进制（约 97 MB，之后由 Docker 层缓存复用）；完全离线的部署须先在联网机器上构建并导出镜像。

### 功能与修复

- 新增用户定时智能体任务（Beta），支持 cron、时区、独立 Project 和立即运行；重叠执行跳过，错过的触发合并处理。
- 空闲线程可主动压缩上下文，达到预算 85% 时提示操作。
- 深度研究 Skill 默认在当前 Workdir 的 `outputs/` 生成独立 HTML 阅读文档，不再依赖 `html-preview`；用户指定其他格式时以用户要求为准。
- 修复硅基流动、OpenCode 与 GLM Coding Plan 的推理内容在流式输出和历史回读中丢失，旧记录仅恢复已保存内容。
- 修复普通 HTTP 环境创建 API Key 无响应，重试沿用同一幂等请求 ID；公网部署仍须配置 HTTPS。
- 修复子智能体禁用工具后仍可调用后端执行，禁用状态在执行端拒绝工具访问。
- Sandbox 在首次文件或命令操作时创建，纯文本 Run 免去容器冷启动，首次工具调用仍可能等待启动。

## v0.7.2 (2026-09-02)

::: warning Beta 升级说明
从 v0.7.1 或更早版本升级时，仍须先完整备份 PostgreSQL、MinIO 和文件卷，并按[生产部署与升级](../advanced/deployment.md)执行停机迁移；不要只恢复其中一项。
:::

- Project Workdir 内的 `write_file` 与 `edit_file` 在默认审批模式下可自动放行；Project 外写入和 `execute` 继续要求审批，Sandbox 文件权限边界不变。
- 修复文件夹上传未保留相对目录结构和文件统计的问题。
- Agent 交付物支持选择保存目录；Office/PDF 预览和对话绑定模型优先级得到修复。
- CLI 新增 `yuxi agent list` 与 `yuxi agent show <slug>`：列出服务端授权可见的主 Agent，查看角色过滤后的模型、Skills、系统提示词和工具配置，支持 remote 选择和 JSON 输出。

## v0.7.2.beta1 (2026-08-23)

::: danger Beta 版本与数据风险
v0.7.2.beta1 包含不可逆的数据与文件布局迁移，主要影响历史对话线程、附件、Agent 产物和运行状态。本版本用于验证升级路径，不建议在重要、生产或缺少可恢复备份的环境中运行。
:::

::: warning 升级前检查与迁移
1. 自动迁移只支持从 v0.7.1 正式版或当前 v0.7.2 schema 升级；运行过未发布 Workdir 中间 schema 的实例会被明确拒绝。
2. 停止业务写入，在同一停机时点完整备份 PostgreSQL、MinIO 和 `docker/volumes/yuxi`，并确认备份可以成套恢复。
3. 用与重启时完全相同的 Compose、env file 和 profile 参数运行 `bash scripts/migrate-storage.sh ...`；迁移成功前不要启动新 API 或 worker。完整命令以标签 v0.7.2.beta1 的部署文档和脚本为准，当前版本文档不再提供该脚本。
4. 任一阶段失败后保持 API/worker 停止并保留完整日志，修复冲突后重跑同一命令；回滚须检出 v0.7.1 并从同一停机时点成套恢复，禁止只恢复其中一项。
5. 每个历史顶层 Conversation 会获得 implicit Project，子 Conversation 继承所属 Project；旧 `threads/<thread-id>/user-data/uploads|outputs` 导入 `projects/<uuid>`，附件和 artifact 路径被重写，每类旧源在自身目标提交并回读成功后清理。
6. 非终态 AgentRun 会收敛为可观察失败；v0.7.1 的 SQLite checkpoint 不迁移，未完成的审批、中断、摘要或执行状态无法恢复，请先完成或终止重要运行。
7. 持久 UserWorkspace 与 Skill source/projection 的所有权统一为 `1000:1000`，目录和普通文件权限收紧到 owner-only，依赖其他宿主机用户直接读取的自定义脚本需提前调整；`config/base.toml` 与共享 Skill 迁移到 PostgreSQL 和新 Skill source，个人 Skill 保留在各用户 UserWorkspace。
8. 历史知识库 Markdown 与 `public` bucket 图片不会自动迁移到私有 bucket，升级后旧 URL 仍可能匿名可读；重要知识库应重新解析生成私有图片，核对新结果后再清理旧公开对象。
9. 管理员此前创建的 stdio MCP 会被禁用且无法重新启用，需迁移为 SSE 或 Streamable HTTP 或直接删除；代码内置的系统 stdio MCP 不受影响。
10. 重建或升级 Redis 后需重启 worker，并等待 `/api/system/ready` 恢复后再接入流量。
:::

- 新增 Project 资源并作为 Workdir 归属 Owner：Conversation 只保存不可变 `project_id`，默认对话创建 implicit Project；多个 Project 可共享目录，顶层 Conversation 的 runtime 仍相互隔离。
- LangGraph checkpoint 固定使用 PostgreSQL，删除 SQLite saver 和旧 checkpoint 自动迁移。
- Agent 配置新增 Skill 预加载：指定 Skill 的说明和依赖工具从首轮模型请求起可用，并受当前用户授权、Agent Skill 列表和 LITE 能力边界约束。
- 新增用户级 Memory：开启后仅主 Agent 可读写 UserWorkspace 的 `agents/MEMORY.md`，并可按需搜索本人历史对话；SubAgent、关闭开关和非法 Run owner 不能使用。
- 新增工具审批与完全信任模式：默认审批只拦截 `write_file`、`edit_file`、`execute`，只读 filesystem 工具直接执行；模式可由 Agent 配置、线程选择和单次请求覆盖，并被子智能体继承。
- 新增智能体请求队列：同线程运行中的新请求持久化排队并按 FIFO 自动执行，也可设为 Steer 在下一次模型调用前接力；支持查看排队位置、单条取消和刷新恢复，`reject` 策略在不能立即执行时拒绝；interrupted 必须先完成 resume。
- 新增个人 Skill：保存在 UserWorkspace 且不入库，个人版本覆盖同名共享版本，共享 Skill 仅管理员可安装。
- 统一 Agent、Skill 与知识库共享权限为 `none/read/manage`：旧 `share_config` 启动时迁移为 v2 且只回填只读范围，创建者与超管保留管理权；非管理员创建或编辑的 Agent 共享范围收敛为仅个人可见。
- 修复公开图片上传的存储型 XSS：服务端校验真实图片内容，仅接受 PNG、JPEG、WebP、GIF；登录新增 IP 级失败限速，超限返回 429 与 Retry-After，并与账号级锁定叠加。

## v0.7.1 (2026-07-17)

### 安全

- 生产 Compose 不再回退到公开的 Neo4j、MinIO 和 PostgreSQL 默认凭证，要求显式配置 JWT 随机密钥与实例标识，缺失时拒绝启动并提示变量名；管理员初始化、创建用户、创建部门管理员和修改密码均要求不少于 8 位。
- 每个动态 Docker 沙箱使用只与 provisioner 相连的独立网络，沙箱之间不能互访，也不再加入业务 `app-network` 或发布宿主机端口；生产 Compose 同时移除 PostgreSQL 和解析服务的宿主机端口。
- 公开头像和 Agent 图片改用同源 `/minio/public/...` 只读代理；MinIO `9000` 与 `9001` 无需对外开放，私有 bucket 不进入前端代理。
- Markdown 渲染在展示时把历史 `http(s)://<host>:9000/public/...` 图片链接转换为同源 `/minio/public/...`，无需重写已有 `.md` 文件或重新解析文档。

### 破坏性变更

- 沙箱 provisioner 强制要求 `SANDBOX_PROVISIONER_TOKEN`：升级前运行初始化脚本自动补生成，或手工用 `openssl rand -hex 32` 生成并写入 `.env` / `.env.prod`；API、worker、provisioner 必须使用同一个值，且不能写入 `sandbox.env`。已有动态沙箱会因网络不匹配被删除并按新网络重建。
- API Key 收紧到具体用户：升级前在 0.7.0 库执行 `SELECT id, name, department_id FROM api_keys WHERE user_id IS NULL;`，决定归属用户并手动 `UPDATE`；未绑定的 Key 升级后会被静默删除且无法恢复，迁移会输出 `Schema migration will delete N unbound API key(s)` 告警。
- Dashboard 收紧到 superadmin：0.7.0 中 `role='admin'` 的运维用户升级后失去访问权限，应用内无自助提权路径，需在数据库中改为 superadmin；首装场景的首个管理员始终是 superadmin。
- 生产环境 CORS 默认拒绝跨域：须显式设置 `YUXI_CORS_ORIGINS`，未设置时拒绝所有跨域，设为 `*` 时自动关闭 credentials；同源部署不需要额外配置。
- `GET /api/system/config` 由 admin 放宽为任意登录用户可读，会暴露 `sandbox_provisioner_url`、`sandbox_virtual_path_prefix`、默认模型 ID 等基础设施信息（不含密钥）；保密要求更高的部署应通过反向代理限制该路径。

### 开发记录

- 修复 Milvus 知识图谱子图查询忽略 `max_depth` 的问题。
- 工作区 `agents` 目录新增 `USER.md` 与 `MEMORY.md`，与 `AGENTS.md` 一起在 Agent 运行开始时加载；首次创建写入标题和说明，已有内容保持不变。
- 上下文压缩状态同步到前端：压缩期间加载文案显示“正在压缩上下文”，结束后恢复。

- 知识库文件列表新增文件级 Token 内容量与创建人头像、用户名；详情页改为整页 loading，并修复目录刷新时旧请求覆盖当前列表的抖动。
- 知识库编辑配置移除“自动生成问题”开关。
- 智能体、知识库、用户管理卡片统一更多菜单，普通智能体卡片新增“去对话”。
- 修复 API/Worker 镜像构建失败：后端要求 Python `>=3.12,<3.14`，基础镜像同步到 `python:3.13-slim`，`COPY` 源路径改为相对仓库根目录。
- 新增 `/api/user/config`，登录用户可读写自己的配置；`enable_memory` 仅持久化与展示，不接入运行逻辑。
- 新增 PaddleOCR 云端解析器 `paddleocr_vl_1_6` 与 `paddleocr_pp_ocrv6`。
- 代码块新增复制按钮，图片可点击全屏预览；新增 Markdown `html:preview` 围栏预览。
- 新增历史对话搜索与 `/api/chat/threads/search`，按当前用户 active 对话的非工具消息检索。
- 任务中心改为只读进度面板：取消请求提示“取消请求已提交”；修复关闭时状态锁与 worker 互相等待的死锁；后台任务默认 6 小时上限，可用 `TASKER_DEFAULT_TIMEOUT_SECONDS` 调整，超时取消并等待业务协程清理。
- 知识库访问迁移为内置 `knowledge-base` Skill：内置 Agent 不再默认挂载知识库工具，改为激活 Skill 后按需加载，`knowledges` 仍是资源范围与权限边界；启用知识库但未选该 Skill 时配置页提示，保存不阻断。新增 `search_file` 工具按文件名搜索知识库文件。
- 新增 `yuxi-cli`（已发布 PyPI）：配置写入 `~/.yuxi/config.toml`，登录走 device flow，登录前校验服务端版本至少 `0.7.1`（`0.7.1.dev*` 兼容）；`yuxi kb upload` 默认只上传 `.md/.txt/.docx/.html/.htm`，`--concurrency` 默认 10、上限 300，`--force-upload-file` 跳过同名预检。
- 安全加固：CLI token 兑换改为 `POST /api/auth/cli/sessions/token`，`device_code` 走请求体，`config.toml` 以 `0600` 创建。API Key 必须绑定具体用户，绑定用户失效时直接拒绝，不再回退部门管理员或 superadmin，用户软删除同步禁用其 API Key；升级时启动 schema 演进会清理历史未绑定用户的 API Key，并把 `api_keys.user_id` 收紧为非空。Dashboard 仅 superadmin 可访问。CORS 由 `YUXI_CORS_ORIGINS` 配置，生产未配置时不开放跨域，显式 `*` 时关闭 credentials。
- 修复文件入库/解析成功却被统计为失败（#793）与 Windows 初始化脚本生成 JWT 失败（#804）。
- 大规模知识库文件列表改为目录懒加载与服务端分页；“待解析/待入库”统计卡改为提交后台任务，显式选中单次上限 1000 个 ID；移除普通上传接口的 `allow_jsonl` 参数。
- 思维导图支持增量更新（`GET /mindmap/diff`、`POST /mindmap/generate` 的 `incremental`），删除文件后自动移除对应节点。
- `read_file` 仅支持 UTF-8 文本与图片，PDF/Office 引导使用 `ocr_parse_file`；新增默认 OCR 引擎配置 `default_ocr_engine` 与内置 `ocr_parse_file` 工具，后者只解析沙盒 user-data 下的文件并写入 `outputs/ocr/*.md`，不写入知识库。
- 供应商管理新增默认模型保护，阻止删除、停用默认模型所属供应商或移除当前默认模型。
- 评估数据集生成支持断点续跑（`YUXI_DATASET_PERSIST_BATCH_SIZE` 默认 1）与 resume 接口，失败数据集可查看已持久化题目。
- 新增管理员可配置项 `summary_keep_messages`、`summary_prompt`、`summary_tool_result_token_limit`、`max_execution_steps`。
- 恢复 OpenAI 兼容 provider 的工具调用流式，替代 v0.7.0 的按 provider 禁流式处理。
- 新增 Agent 评估入口 `POST /api/agent-invocation/eval/runs`、`yuxi agent eval` 与外部调用入口 `POST /api/agent-invocation/agent-call/runs`（支持 `async_mode=true`，模型覆盖只走 `model_spec`，不能用 `agent_call_meta.context` 覆盖 Agent context）；两类对话不出现在用户对话导航。
- 子智能体新增 `subagent_start/status/cancel/await` 工具，同一用户、同一子智能体、同一对话线程已有运行中 run 时返回 busy，等待超时返回 504；不支持以子智能体 run 为父 run 再创建子智能体。
- 移除旧 `POST /api/chat/thread/{id}/resume`，恢复审批统一走 `POST /api/agent/runs` 的 `resume` 载荷；升级时 `agent_runs` 旧字段静默回填到新字段。
- 系统配置以 PostgreSQL 为唯一持久化来源，移除 `enable_reranker` 与 `default_agent_id`；存储域与 sandbox 配置仍是启动期环境变量，修改后需重启。

## v0.7.0 (2026-06-13)

### 破坏性变更

- 模型配置：移除旧版 v1 配置与 Ollama，运行时统一 `provider_id:model_id`，自定义 provider 从文件迁移到数据库。
- 智能体：`AgentConfig` 收敛为数据库持久化的一级 `Agent`，内置 Python Agent 改为智能体后端，前端只提交 `agent_id`。
- 知识库：移除 Upload 与 LightRAG 能力，类型收敛为 Milvus 与只读连接器，API 统一 `/databases/{kb_id}/xxx`；移除 `/home/gem/kbs` 沙盒映射。
- Agent 资源：未显式配置工具、知识库、MCP、Skills、子智能体时默认启用当前用户可访问的全部资源，显式选择后按允许列表过滤。
- Skill：元数据改用 `source_type/share_config/enabled`，内置 Skill 启动同步入库并默认全局启用。
- 移除 sandbox provisioner `local` 别名、ask_user_question 单问题旧协议、JWT 历史默认密钥判断与运行事件数字 seq 兼容。
- 身份命名：业务登录标识统一为字符串 `uid`，`user_id` 仅保留给外部响应的数值 `users.id` 或真实外键。

### 开发记录

- 新增内置「深度研究」多智能体（`deep-research` 编排器与 `research-explorer`、`fact-verifier` 子智能体）与 `deep-research` Skill；新增通用子智能体 `general-purpose`。
- 子智能体改为 `agents.is_subagent=true` 的 Agent-backed 形态，移除独立 `subagents` 表；子智能体不能再嵌套子智能体。
- 新增 Notion Data Source 只读知识库；知识库共享权限改为全局共享、部门共享、指定人可访问三档，部门共享必须包含当前用户部门。
- 新增知识库 Chunk 持久化与图谱检索；知识库评估的数据集、题目、运行与逐题结果统一入库。
- 新增用户级沙盒环境变量 `/api/user/agent-env`；本版本对 SiliconFlow MiniMax 与阿里云百炼的工具调用禁用流式，正文仍流式。

## v0.6.2 (2026-05-22)

### 新增

- 新增个人工作区：用户级 workspace API 与“工作区”页面，支持浏览、预览、编辑、上传、下载、删除。
- 新增独立模型配置模块与“模型配置”页面。

### 优化

- 普通管理员可完整管理 Tools、MCP、SubAgent、Skills。

### 修复

- JWT 鉴权加固：移除历史默认密钥回退，校验 `iss/aud`，拒绝已删除或锁定用户的旧令牌。

## v0.6.1 (2026-04-24)

### 新增

- 知识库导航合并为单一入口，文档与图知识库在页面 header 切换。
- Skills 支持远程安装：填写 `owner/repo` 或 GitHub URL。

### 修复

- 沙盒 `workspace` 收敛为用户级隔离；下载与删除按解析后的真实路径校验允许目录，阻止软链接逃逸。
- MCP 配置改为每次从数据库读取最新值，不再以 `MCP_SERVERS` 为运行前提。

## v0.6.0 (2026-04-01)

### 新增

- 后端包重构为 `backend/package/yuxi`；新增 LITE 模式（`make up-lite`），启动时不加载知识库与图谱模块。
- 新增沙盒与沙盒文件系统：虚拟路径前缀默认 `/home/gem/user-data`，工作台可预览与下载，附件上传直接落盘沙盒。
- 新增 `present_artifacts` 工具，Agent 可将 `outputs/` 下的结果作为交付物展示。
- 新增 API Key 认证、subagents 与内置 Skills `deep-reporter`、`mysql-reporter`。

<!-- 添加到这里 -->

### 修复

- 沙盒目录隔离：`workspace` 改为共享目录，`uploads/outputs` 保持 thread 级隔离。
- 修复 LightRAG 同库并发写入失败与线程 Agent 配置错位。

<!-- 添加到这里 -->

---

## v0.5

### 新增

- 支持 Deepseek OCR；RAG 检索支持按文件 pattern 检索（Agentic Mode）。
- 知识库处理重构为上传—解析—入库三阶段，Office 文件改用 docling 解析。
- MCP 配置改为数据库控制 [#469](https://github.com/xerrors/Yuxi/pull/469)。

### 修复

- 沙盒改为 thread-local AIO provider，固定 `/home/gem/user-data/{workspace,uploads,outputs}` 路径，移除公开 `/api/sandbox/*` 生命周期接口；线程附件直接落盘 `uploads`。

## v0.4

### 新增

- 新增多模态（图片）支持与附件智能体中间件，详见[智能体配置文档](https://xerrors.github.io/Yuxi/agents/agents-config)。
- 新增 DeepAgents 深度分析智能体，支持 todo、files 渲染与文件下载。
- 新增知识库思维导图、示例问题生成与文件夹/压缩包上传（[#335](https://github.com/xerrors/Yuxi/pull/335#issuecomment-3530976425)）。
- 新增知识库评估，仅支持 Milvus，详见[知识库评估文档](https://xerrors.github.io/Yuxi/intro/evaluation)。

### 修复

- 修复重排序模型与检索配置未生效
- 修复消息中断后消息消失；工具调用结果为空时调用已成功，状态仍停在调用中
- sandbox 文件系统 `ls` 异常改为返回错误消息，不再中断聊天
- 状态面板文件树改用 `/api/filesystem/*` 按层加载；新增 `/api/viewer/filesystem/*` 浏览、读取与下载

### 破坏性更新

- 移除 Chroma 支持
- 移除模型配置预设 TogetherAI

## v0.3

### Added

- 新增 tasker 模块，侧边栏管理后台任务，历史任务仅取前 100 条
- 0.3.5 新增 MinerU 2.5 解析、SQL Viewer 智能体、MCP common + special 创建方式
- LightRAG 知识库支持修改 LLM

### Fixed

- 修复本地知识库 metadata 与向量数据库不一致、文件选择跨数据库、文件校验计入失败文件
- 修复工具渲染异常、ReAct 智能体消息顺序错乱且不默认调用工具、上传阻塞主进程

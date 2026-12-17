# 中间件

中间件在模型调用、工具调用或 state 更新的边界运行，把文件、Skills、插件、审批、上下文压缩和用量统计接到 LangGraph Agent。Graph 创建前完成用户资源和权限归一化，运行中的最新授权由执行边界复查，规则见[Agent 运行机制](../mechanisms/agent-runtime.md#资源权限)。

## Graph 创建前的准备

`prepare_agent_runtime_context` 按当前用户和 Agent 配置解析内置工具、知识库、MCP、普通 Skills 和插件选择，并保留原始选择供运行中重新解析。工作区的 `agents/AGENTS.md` 和 `agents/USER.md` 追加到系统提示词，每个文件最多读取 64 KiB，超出时标注已截断。没有完成准备的 Context 不能构图；准备阶段的资源快照不能代替工具执行时的目标授权检查。`checkpoint_only` 构图只供归属已验证的取消服务读取状态，不注册工具和命令、长期记忆中间件。

## 内置中间件顺序

顺序以 `ChatbotAgent` 的 `graph.py` 为准，可选项只在条件满足时加入。`ToolErrorGuardMiddleware` 在最外层隔离普通工具异常，保留取消与 interrupt 传播。工具审批在 `default` 模式拦截 Project 外的文件写入、`execute`、`stop_command` 和新建定时任务。网络重试耗尽后抛出异常，不合成助手消息，Run 记录错误类型和原因，Turn 结算为失败。靠前的中间件在调用链外层，`after_model` 按逆序执行，所以授权先于审批产生等待点；同一 Graph 内工具重名会在构图时失败。协作消息由目标会话的输入队列消费，不经过中间件，见[会话协作](./session-cooperation.md)。

## Skills、插件和知识库

普通 Skill 每次模型请求注入摘要和预加载正文，不开放工具。插件通过 `load_plugin` 保存激活记录，从下一轮模型请求起开放当前获授权的能力。知识库插件 `knowledge-base` 的模型可见性由插件激活与运行授权决定，目标知识库由执行权限检查把关，链路见[工具系统](./tools-system.md)和[知识库机制详解](../mechanisms/knowledge-base.md)。

插件继承 `YuxiPlugin`，在 `registry.py` 的 `REGISTERED_PLUGINS` 中登记插件类和装配顺序。专属工具名不能与内置工具、平台保留名或其他插件重复，标识、入口 Skill 和名称同样唯一。校验在部署边界执行，冲突时插件目录整体加载失败。目录和发布示例见[开发插件](./plugin-development.md)。

## 文件和附件

内嵌媒体转存到 `outputs/blobs/`，工具返回的 base64 图片写到 `outputs/tool_media/`。写失败只记录告警并保留原结果；删除媒体文件会让引用它的消息在模型再次加载时收到文件不可用的提示。

上传先保存隔离的附件草稿。提交消息时接收事务把附件绑定到 Input，文件写入当前 Project Workdir；文件就绪后消费事务创建 Message 并绑定最终附件，提交后才投递 Run。协作成员共享同一 Project Workdir，各自拥有 Thread、Input、Turn、Run、消息历史和 checkpoint；共享文件的修改对其他成员可见，消息与执行归属仍由各自记录隔离。状态与边界见[输入队列与调度](../mechanisms/agent-request-queue.md#状态与故障恢复)和[沙盒机制](../mechanisms/sandbox.md)。

## Summary 上下文压缩

Summary 在文件和 Skills 等中间件之后运行。请求达到唯一压力阈值后，先精简当前请求的工具结果并重新计量，仍达到同一阈值才写入历史文件、生成摘要并更新 checkpoint。它不删除 PostgreSQL 聊天消息，内部摘要模型调用不算用户可见回复。默认阈值 256K token，摘要后保留最近 10 条消息。归档历史或媒体失败时抛出异常，不写入半成品 checkpoint；摘要模型请求按当前调用者重新授权。细节见[上下文压缩机制](../mechanisms/context-compression.md)。

## Token 用量

`TokenUsageMiddleware` 记录两类数据：近似上下文 token，每次调用都记，用于摘要阈值和状态面板；主模型返回的 `usage_metadata`，按最近调用、当前 Run、线程和模型分桶。

`siliconflow-cn` 和 `siliconflow` 在 Provider 用量黑名单：仍提供近似上下文统计，但不写入实际用量聚合，只计入无法取得可信用量的调用次数。Summary 内部的摘要模型调用不计入。Run 入口重置 Run 级累计并剔除历史 checkpoint 里不可信供应商的用量桶；终态时 worker 把匹配当前 `run_id` 的快照写入 `AgentRun.token_usage`，父 Run 和子 Run 分开保存。

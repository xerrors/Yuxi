# 会话协作

会话协作让主会话 A 把任务交给成员 B，并在同一轮里收回结果。A 与 B 须属于同一用户、同一 APP，A 启用协作插件；B 可以是任何活跃会话，不必启用插件。

A 用 `create_session` 创建 B 并提交说明；B 独立执行，回答和审批由用户在 B 的会话里完成；A 用 `list_sessions` 查状态、`wait()` 收结果，失败时按[失败与恢复](#失败与恢复)处理。

每个成员有独立的 Thread、输入队列、Turn/Run、消息历史和 checkpoint；树内成员共享同一 Project Workdir，跨项目任务使用目标会话自己的工作目录。

## 启用会话协作

在智能体的插件配置里勾选「会话协作」；之后修改智能体配置只影响新会话。模型调用 `load_plugin("session-cooperation")` 后获得协作工具和当前会话身份。

B 不启用插件也能执行并交付结果，但不能主动联系 A，进展只能写进回答由 A 收取。未选择插件的会话调用 `load_plugin` 返回「插件未启用，不能加载。」。

## 身份与创建

会话加载插件后，每次模型调用前都带上 `thread_id`、标题、`parent_thread_id`、`root_thread_id` 和执行名额上限。

B 要联系 A，先在自己的会话里加载插件。A 创建的子会话用身份里的 `parent_thread_id`；其他会话改用消息正文前缀 `[Session <thread_id> / message]` 里的发送方 ID。

`list_agents` 列出当前用户可运行的 Agent 配置，私有配置只供所有者运行。

`create_session(title, description, agent_id=None, mode="child")` 创建 A 的直属子会话并提交首条输入，返回 `thread_id` 和 `input_id`。`mode="root"` 创建独立顶层对话，继承当前项目、配置和审批选择。重放同一工具调用时参数必须与首次一致，不会新建第二个会话。

省略 `agent_id` 时 B 继承 A 的模型和配置；指定时冻结目标 Agent 的提示词、插件、Skills、工具、MCP 和知识库，审批模式沿用 A 的当前选择。后端在创建前重新校验当前用户对目标 Agent 的运行权限，`list_agents` 不替代这次校验；执行中会复查可见性，权限撤销后当前运行终止。

`description` 不能为空，写明目标、资料和交付要求。B 不继承 A 的历史和 checkpoint，只收到这段说明、自己的附件和共享目录里可读的文件；共享 Workdir 里避免同时修改同一文件。

「最大协作深度」默认为 1，根会话算第 0 层，设为 0 即关闭新增子会话；`mode="root"` 不受限制。超限时 Session 与 Input 都不会创建。

## 工具与用户操作

后端在每个协作工具调用上复核 Run 租约、用户和 APP 授权。

`send_message(thread_id, content, mode="steer")` 把正文存为带发送来源的 Input。目标运行中时 `steer` 在安全边界接续当前轮，空闲时开启新一轮；`mode="follow_up"` 按 FIFO 排队派发独立任务。目标等待人工回答或审批时，消息被拒绝。

返回的 `input_id` 只表示平台已接收输入，不表示 B 已处理；只有加载了插件的 B 能主动告知进展。

`list_sessions()` 返回当前项目目录；`list_sessions(scope="all", offset=10)` 按更新时间倒序返回同用户、同 APP 的历史目录，`offset` 必须非负。每项只含会话与当前 Turn 的状态和等待类型，不含结果正文。

`wait()` 收取本轮通过 `create_session` 或 `send_message(mode="follow_up")` 派发的任务。派发两份时，一份结束就能拿到它的结果和另一份的当前状态，再调一次继续等。

`wait(thread_id=...)` 的目标须属于当前用户和当前 APP，也可以是用户直接开启的对话，但不能是 A 自己。工具记下调用时目标正在进行的 Turn，即使目标已开始下一轮，返回的仍是原来那一轮的结果。

两种调用都返回 `reason` 和 `results`；`reason` 为 `results_ready`、`nothing_to_wait_for`、`user_message`、`session_message` 或 `timeout`，`timeout_seconds` 默认 300 秒、范围 1–1800 秒；`results` 每项含 `thread_id`、`status`、`output` 和 `error`。

回看历史用 `read_thread_messages(thread_id=...)`，默认读取最近一条对话消息；传 `input_id` 或 `turn_id` 查某次提交，两者只能给一个。`cancel_turn(thread_id, turn_id)` 取消指定轮次，`turn_id` 从 `list_sessions` 取得，历史和已产生的文件保留。

用户在侧边栏「协作详情」选择会话即可打开它的消息页，直接输入、引导当前轮、回答或审批；这些操作不会向父会话插入消息，父轮次结束或失败时后代的工作保留。

「停止全部」停止整树的 Run 和队列消费，已提交的沙盒命令由 Runner 继续处理；清理完成后「继续队列」重新消费待处理输入。全树停止后用户发新消息会优先恢复目标会话，其他成员的旧待办保持暂停。

整树还有执行中的任务、等待、待处理输入或运行时清理时，归档主会话会被拒绝；归档不删除成员历史和已有文件。

## 失败与恢复

- 深度超限时减少层级、调整系统设置或改用 `mode="root"`。
- Agent 不可运行或已删除时用 `list_agents` 重新确认；账号失效或 Project 不可访问，恢复后重试。
- 目标 Session 不存在、不属于当前用户与 APP 或已归档，用 `list_sessions` 重取 `thread_id`；目标等待人工回答、审批或清理时消息被拒绝。
- 整树停止期间不能提交新工作，等清理完成后继续队列；来源 Run 租约失效时不能执行工具副作用；`wait` 返回 `timeout` 时继续等待，`status` 为 `failed` 时从 `error` 读原因。

## 执行名额与环境

根会话和所有后代共用执行名额，上限由「协作树并发执行上限」控制；排队、等待用户或等待协作任务时释放名额。默认值和调整方式见[Agent 并发容量](../advanced/agent-concurrency-capacity.md)。

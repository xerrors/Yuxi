# Agent 输入队列与调度

用户提交的一条消息先成为持久 Input，排队后由消费事务变成正式 Message，并绑定到一轮 Turn 和一段 Run；提交成功时消息可能仍在排队。本页只覆盖 Public Thread 的持久输入、优先队列、steer、控制输入和失败恢复。入口是 `POST /api/v1/agents/sessions`（`201`）和 `POST /api/v1/agents/sessions/{session_id}/events`（`202`），请求体、字段和状态码以 [Agents Public API](../advanced/agents-public-api.md) 为准，协作会话的差异见[会话协作](../agents/session-cooperation.md)，执行装配见 [Agent 运行时上下文](./agent-runtime.md)。

## 提交与排队

队列按用户、APP、Agent 和 Thread 隔离。PostgreSQL 保存全部业务事实，Redis 只负责 ARQ 投递和取消加速。正式历史、搜索和模型记忆只读 Message，队列预览读 Input 原文。

权限在两处执行。HTTP 边界把凭据解析成含 `uid`、`app_id`、`api_key_id` 的作用域，用例按 `uid` 与 `app_id` 锁定 Thread，不匹配返回 `404`。Agent 可见性、附件归属和有效期写入前再校验，失败即拒绝。归档 Thread 拒绝新输入和领取并返回 `409`，历史、队列与详情仍可读；会话内仍有 pending Input、活跃 Turn 或未终态 Run 时，归档也返回 `409`。

普通消息的 `mode` 表达优先级和切入时机。未指定 mode 时按运行中 steer、空闲 follow-up 选择。等待回答、审批或取消清理时拒绝普通消息并返回 `409`；协作等待时默认 steer 并唤醒当前 Turn，显式 follow-up 进入 FIFO。steer 同时带模型或审批配置返回 `422`。

每个 Input 在接收时复制会话的完整 Context 并原子应用单次模型与审批覆盖；领取时不重读 Agent 定义或默认值，会话更新只影响之后接收的 Input，运行身份与授权在执行边界重新取得。

创建 Thread 和提交事件都要带 `Idempotency-Key`。相同幂等键和意图返回原 Receipt 及 Input ID，不重新入队，不再次解除队列暂停；同键改变事件类型、模式、内容或附件列表返回 `409`。

提交响应丢失时按原键查询 `GET /sessions/{session_id}/receipt?idempotency_key=<key>`。回执 `404` 只说明这次查询没发现记录，原请求仍可能在途，应继续用原键重放，不要换键重发。

两类 pending Input 都不绑定 Turn。调度顺序：带恢复意图的输入排最前，多条时最新接收的在前；其余输入里 steer 在 follow-up 之前，同类按 `received_seq` 升序。

`yuxi.session.input.promote` 把 pending follow-up 原地转为 steer，保留 ID、正文、附件及接收顺序；已消费、已取消、会话归档、附件未就绪或 Turn 等待时返回 `409`，队列暂停时不解除暂停。

## 领取与合批

线程没有活跃 Turn 且队列未暂停时，调度器在同一 Session 锁和事务内领取优先队头，创建 Turn 与首个 Run 并固定消费归属，提交后才投递 ARQ。Thread 非 active、前一轮运行清理未完成、协作树已停止、队头附件未就绪或 Workdir 不可用时，不创建 Turn 和 Run，也不跳过队头。

批次从队头开始，队头必须就绪。队头之后只有同时是 steer 且附件就绪的输入才并入，遇到 follow-up、未就绪附件或带恢复意图的输入即结束。合批沿用批次首个 Input 的冻结配置和执行来源。

消费事务把 Input 标为 `consumed`，按顺序逐条创建 Message，并把该 Input 的全部附件绑定到它的最后一条用户 Message；任一步失败整批回滚。一条 Message 的附件只能来自它自己的 Input。输入已消费只说明它进入执行记录，不能证明模型读到了哪些内容。

## 运行中的引导：安全接管

当前模型调用和并行工具批次完成后，工具结果及 checkpoint 先保存；`SteerMiddleware` 在下一次模型调用前，或无工具轮次的模型调用结束后触发安全接管。旧 Run `yielded`，同一 Turn 创建下一 Run。首次模型调用前让位的 yielded Run 可以没有 AI 输出，completed 的 Run 仍要求自身输出。正在执行的外部工具不因 steer 被强制停止或撤销。

接管只在这些条件同时满足时发生：队列未暂停，Turn 处于 running 或协作等待，最早的 pending steer 附件已就绪，Workdir 可用，并且它就是当前批次的队头。若模型前已让位但事务内已无就绪引导，原 Run 保持 running，由同一 owner 从 checkpoint 继续，不重放原始输入或已完成工具。

## 等待与恢复：等待点

人工问题或审批使当前 Run `interrupted`、Turn `waiting`，等待点保存绑定的 Run、问题或工具调用 ID。等待期间已有 follow-up 保留，新普通消息被拒绝。

客户端提交带 `turn_id`、`waitpoint_id` 和完整结构化回答或审批的恢复事件后，等待点只消费一次，并在同一 Turn 创建下一 Run。旧等待点不能恢复已经切换或取消的工作。回答必须覆盖等待点的全部问题并保持顺序，审批决定必须在等待点允许的范围内，否则返回 `422`。

## 取消与继续

`yuxi.session.input.cancel_input` 只取消选中的 pending Input，保留正文及附件归属，不生成 Message，也不释放附件供其他输入复用。输入已被领取或取消时返回 `409`。取消最后一条待办时清除空队列的暂停标记。

取消 Turn 先设置 `cancelling`，有 pending Input 时暂停队列并保留输入，空队列不设置暂停。worker 确认 Run 已停止且必要资源清理完成后直接结束 Turn，人工等待取消则先清理 checkpoint。重复取消返回原目标；已切换 Run 时可用 `expected_run_id` 拒绝陈旧操作，Turn 已结束时返回 `409`。已提交的沙盒命令不随取消回滚，见[对话后台命令](./sandbox.md#对话后台命令)。

`yuxi.session.input.continue` 只在当前 Turn 已结束时解除暂停并领取优先队头，不复活取消的 Turn。队列未暂停或当前 Turn 尚未结束时返回 `409`。

## 状态与故障恢复

| 对象 | 状态 | 业务含义 |
| --- | --- | --- |
| Input | `pending`、`consumed`、`cancelled` | 只表达投递，不跟随工作执行重复转态 |
| Turn | `running`、`waiting`、`cancelling`、`completed`、`failed`、`cancelled` | 一轮工作的当前段、等待点和明确结果 |
| Run | `pending`、`running`、`cancel_requested`、`completed`、`failed`、`cancelled`、`interrupted`、`yielded` | 一段执行及其 owner、lease 和结束原因 |

输出、Run 结束和 Turn 结果按明确关联收敛：`output_message_id` 只指向同 Run 的 assistant Message，Turn `result_run_id` 只指向同 Turn 的顶层 Run。Run `yielded` 或 `interrupted` 不是 Turn 完成。

失败、最终超时和取消仅暂停已有待办。用户显式继续时领取原优先队头；提交新的公开消息时，接收事务保存恢复意图并解除暂停，调度器优先单独消费最新恢复消息。新轮成功后恢复旧队列，再次失败或取消则暂停剩余待办；幂等重放、协作与定时输入不触发自动恢复。前轮必要清理未完成时不创建下一轮。

附件先持久接收，提交后由调度入口写入 Workdir 并提交就绪事实，再在同一事务尝试领取。队头未就绪时不创建 Turn 和 Run，也不跳过它；pending steer 未就绪时不能安全接管。准备失败与状态回读见[公开 API](../advanced/agents-public-api.md#图片与文件附件)。

Run 的创建事务提交后，调度器把投递编号和下次检查时间写入 PostgreSQL 的 `agent_run_dispatches` 表。登记事务提交后，ARQ 接收通知。每个 Run 只保留一条投递记录。首次投递沿用 `run:{run_id}`，补发编号从 `:1` 起算。投递编号不代表执行次数，只有取得执行权才会创建 `agent_run_attempts` 记录。

Worker 启动时检查待办，每轮结束后等 30 秒再查。恢复范围是活跃会话当前 Turn 下没有投递记录或已到检查时间的 `pending` Run。多个 worker 竞争同一条记录，只有一个能登记本轮检查。调度器释放数据库锁后才访问 Redis。

- 通知仍在排队或等待 ARQ 延时重试时，保留原编号和排队位置。
- 通知丢失、任务结束或 ARQ 显示执行中，Run 却仍未领取时，调度器复查 Run 状态，换编号补发。首投后最多连续补发 3 次，每次投递后至少等 30 秒再查。扫描耗时和排队时间另计。
- Worker 已收到通知，但协作名额已满、协作树已停止或上次清理尚未完成时，Run 保持 `pending`。下轮重新投递，等待不计入补发次数。
- 最后一次检查确认没有通知在排队、当前 Run 仍未领取时，Run 以 `dispatch_exhausted` 失败。当前 Turn 和正式消息标记失败，已有待办暂停。用户可重新提交消息或继续队列。
- 传输报错时，`last_error_type` 记录异常类型。恢复扫描复用原编号，避免 ARQ 已接收通知却丢失响应时重复入队。旧检查的迟到结果不能改写新的投递记录。

队首一整页任务都在执行时，worker 下一轮读取后续一页。遇到可领取的任务或到达末页，下一轮回到队首。新旧通知共用原 Run、Turn 和正式消息，只有一个执行者能取得 Run，取消后的 Run 不能领取。

Worker 取得 Run 时记录唯一的执行标识、心跳和租约。已领取的 Run 不回到 `pending`。租约过期后，恢复扫描把 `running` 或 `cancel_requested` 的 Run 标为 `failed / worker_lease_expired`。它仍是所在 Turn 的当前 Run 时，Turn 结束为失败，有待办的队列暂停。单次执行超过 `YUXI_JOB_TIMEOUT_SECONDS` 时，Run 结束为 `failed / execution_timeout`。Worker 中断时若能提交，Run 结束为 `failed / worker_interrupted`，否则由租约恢复扫描收尾。

## 事务与消息归属

接收、配置治理、交互恢复和 checkpoint 结算各由所属 service 提交或回滚，仓储只查询、锁定或 flush；权限和资源删除语义由所属用例决定。Run 创建在已有 Thread 锁内固定当前 Turn、冻结配置、Input 与恢复 Message，提交后由 scheduler 投递同一个 Run；`run_lifecycle` 拥有结算锁序、steer 裁决及 Run/Turn 投影，checkpoint 用例在同一事务对账输出并显式提交，最终回答由 `result_run_id` 绑定，终态提交后才发布公开事件。

## 独立委派

协作会话复用持久 Input、Receipt、优先领取、提交后投递和 lease 链路，各自 Turn 拥有 `current_run_id`、`result_run_id` 和等待点。普通取消只影响指定 Turn，父 Turn 结束不取消后代工作。`send_message` 默认 `steer`，独立工作用 `mode="follow_up"` 排队。用户显式“停止全部”才取消整树在途 Turn 并阻止各队列消费；“继续整树队列”重新调度保留输入。整树在途工作与清理结束后，新消息可解除停止门禁，但只恢复目标会话并优先处理该消息，其他成员旧待办保持暂停。约束见[会话协作](../agents/session-cooperation.md)。

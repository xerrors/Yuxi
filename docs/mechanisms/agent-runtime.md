# Agent 运行时上下文

一次用户请求从提交到最终结果，要经过接收、消费、取得执行权、准备、图执行和结算几个提交点。配置字段见[配置和开发智能体](../agents/agents-config.md)；排队顺序、steer、取消和队列恢复的契约由[输入队列与调度](./agent-request-queue.md)维护。

## 运行入口

Public Thread 接入把普通消息保存为 Input 与 Receipt，不创建正式消息；调度器在消费事务里建立 Turn、首个 Run 和正式 Message，提交后才投递 ARQ。回答或审批恢复在同一 Turn 建立下一 Run。协作工具先创建成员的独立 Thread，再走同一条输入链路提交工作，用创建者关系关联父执行。worker 只执行已持久化的 Run。

worker 领取 Run 时登记唯一 attempt、租约和心跳，之后持续续租；线程仍有未完成的运行清理、协作树已停止或执行名额被占用时拒绝领取。已终态的 Run 被重新投递时只补做清理和通知。领取后校验输入载荷、输入消息、run 类型（`chat` 或 `resume`）、执行账号，以及 Session、Workdir 与协作树归属；任一项不满足就按拒绝原因结算为 `failed`，图不执行。

准备阶段从 Run 上冻结的 `context_snapshot` 装配模型、审批模式、当前运行身份和 Workdir，并按当前用户权限解析工具、知识库、MCP、普通 Skill 和显式选择插件的配套内容。准备结果只属于这一个 Context 对象，`get_graph(context)` 要求 Context 已准备，独立执行入口对新 Context 显式准备。运行入口读取用户工作区的 `agents/AGENTS.md` 和 `agents/USER.md`，把非空内容追加到系统提示词，文件不存在或不可读不阻断运行，每个文件最多读取 64 KiB。当前 Agent 的专属 Skill 自动加入预加载，执行边界复查权限并保留本 Run 已读取的专属根正文，中途新增的绑定在下一 Run 才加载。执行流要求明确的 Thread、Turn 和 Run 身份，检查 Thread 及其 Project 属于当前用户、APP 和 Agent 作用域；缺失身份、归属不一致、资源已归档，或智能体后端在准备后发生变化时显式失败。每个公开事件必须带当前 Thread、Turn 和 Run 的归属，缺少就中止执行。

manifest 从准备结果派生并 write-once 固化，固化失败或与已有 manifest 不一致时执行不开始，历史 manifest 保留原记录。准备期间 worker 持续续租，准备前后各复查一次取消请求。

图结束后，checkpoint 结算在同一事务内对账模型与工具审计、绑定输出消息并提交 Run 与 Turn 终态；提交后才投递接续 Run、发布终态事件并释放执行责任。LangGraph state 保存消息、产物、警告、待确认的 MCP 调用来源、插件激活、本轮已报告的协作结果、恢复输入和用量，checkpoint 只使用 PostgreSQL。

## 等待、恢复与失败

结算按 Session → Turn → steer 队头 Input → Run 的固定顺序取 PostgreSQL 行锁（Session、Turn、Run 用 `FOR NO KEY UPDATE`，队头用 `FOR UPDATE`）；结算、失联恢复和运行清理补偿都经 `lock_run_lifecycle` 取锁，等待取消的清理按同一顺序锁 Thread、Turn 与 Run；恢复入口只锁 Session 与 Turn，并先对 Agent 取 `FOR KEY SHARE`。人工问题、工具审批和协作等待使当前 Run `interrupted`、Turn `waiting`，等待点记录绑定的 Run、checkpoint 中的中断，以及问题或审批调用身份；等待期间拒绝新普通消息、保留已有 follow-up 的规则由[输入队列](./agent-request-queue.md#等待与恢复-等待点)维护。客户端提交带 `turn_id`、`waitpoint_id` 和完整结构化回答或审批的恢复事件后，后端锁住 Thread 与 Turn，在锁内复查 Turn 仍为 `waiting`、等待点 ID 未变、绑定的 Run 仍是 `interrupted`，然后一次性消费等待点，在同一 Turn 创建 `resume` Run 并复制上一 Run 的冻结配置，同一幂等键重放返回原回执；协作等待不经过这个入口，由被等待的 Turn 终态唤醒。结算前发现就绪的 steer 批次时，当前 Run 记为 `yielded`，同一事务消费该批次并在同一 Turn 建立下一 Run。尚未领取的 Run 取消时直接结算为 `cancelled`；运行中的 Run 置为 `cancel_requested`，worker 关闭执行流后用已提交的取消状态收尾，不等租约超时；等待中的取消先按原图的状态 API 清理 checkpoint，再把 `cancelling` 的 Turn 结算为 `cancelled`，清理失败保留 `cancelling`，由恢复扫描补偿。

没有提交结果的失败和取消走同一条收尾：先尽力发布已缓冲的公开增量，发布失败只告警、不影响终态；回读用量，再以仍有效的租约提交终态；终态事务提交后回读 Run 并核对它与执行结果一致，才发布 `yuxi.session.run.settled`。已提交终态的任务被重投递时，按持久清理标记补做清理、通知和后续输入调度。准入拒绝、manifest 固化失败、执行异常、超时、worker 中断和租约过期分别写入 `error_type`；执行异常在同一事务保存一条错误输出消息并结算 `failed`；`YUXI_JOB_TIMEOUT_SECONDS`（默认 3600 秒）到期后结算为 `execution_timeout`，ARQ 外层再保留 30 秒用于清理和提交；进程中断时能提交就记 `worker_interrupted`，否则由恢复扫描收尾。过期的 `running` 或 `cancel_requested` 由恢复扫描按上述锁序结算为 `failed` / `worker_lease_expired`，同时暂停队列并结束当前 Turn，这次运行的结果未知，已发生的副作用按 at-least-once 语义检查。最终 AI 消息含无法解析的工具调用时，checkpoint 结算拒绝正常完成，由既有失败通道保存原因；用户继续输入后，Chat Completions 发送边界（`ChatCompletionsAdapter._get_request_payload`）把历史畸形调用转为失败文本并移除同批补齐结果，合法调用与结果、原始 checkpoint 保留，参数不会被猜测修复后执行。

## 顶层结果与观察边界

Turn 进入 `completed` 时，`result_run_id` 指向同一 Turn 已 `completed` 的顶层 Run；顶层 Run 指 `turn_id` 属于本 Turn、`run_type` 为 `chat` 或 `resume` 的执行段，结算只接受 Turn 的当前执行段作为结果，协作委派的 Run 在成员自己的 Thread 与 Turn 里创建，用 `created_by_run_id` 记录发起它的父 Run，不会成为本 Turn 的结果。Run 完成前必须绑定同一 Run 的 assistant 输出消息，最终 checkpoint 的 AI 消息必须能与当前 Run 的模型生命周期事实对账，缺少任一项都拒绝完成，`output_message_id` 只指向同 Run 的 assistant Message。`interrupted` 和 `yielded` 只表示当前段让出执行权，不是 Turn 完成；`failed` 与 `cancelled` 的 Turn 不写 `result_run_id`，错误取当前 Run 的 `error_type` 与 `error_message`。HTTP `202`、SSE 中断和 Run `yielded` 都不能证明整轮成功，断线后从 Public Session、Input、Turn、Run 与 Items 查询读取接收、消费和结果归属。

## 配置和运行态的区别

`config_json.context` 是跨运行保存的 Agent 配置；Session `config_snapshot` 取创建时的可配置字段与 Schema 默认值，显式模型或审批更新后作用于新输入；Input `context_snapshot` 在接收时复制会话配置并应用单次覆盖，覆盖对应输入及消费它的 Run；`runtime.context` 是配置加用户身份、运行身份与已解析的资源、Skill 快照，只属于当前 Run；LangGraph state 属于当前 checkpoint thread；PostgreSQL 的 Input、Receipt、Turn、Run、Message 记录业务接收、执行与最终结果。

会话创建时保存完整的可配置 Context：模型依次取创建时的显式值、Agent 配置和系统默认，空会话也要验证存在有效模型；会话保存之后，Agent 配置和系统默认值的修改不再改变它。每个时点都以完整的 `context_snapshot` 作为唯一配置来源，执行遇到缺失的快照直接拒绝，不从 metadata 或最新 Agent 配置补值；快照不能替代实时授权，worker 在准备时按当前用户重新取得身份、Workdir 与授权资源。Session 更新和输入接收共用会话锁：后接收的 Input 复制更新后的配置，已接收的输入保持原快照。单次 follow-up 覆盖随消息原子持久化；活动 steer 和等待恢复继承当前 Run 的配置；空闲 steer 合批采用首个 Input 的冻结配置与来源，其余 Input 的配置只保留审计。运行身份不进入快照，`all` 或固定列表只保存资源选择意图，实际资源授权在准备和执行时解析。协作会话继承派发方实际的模型和能力配置，显式选择其他 Agent 时保存目标配置。

## 资源权限

角色上限、共享范围及其修改与治理由[资源权限机制](./resource-permissions.md)解释。Context 首次准备和执行刷新共用同一套资源规范化与 Skill 快照应用规则，并保留原始资源选择，以及同一次执行已预加载的专属根正文。模型输入准备时和每次工具调用前刷新当前的资源与 Skill 授权快照；实际发出模型请求、重试和摘要之前，再复查身份与 MCP 策略并同步 Skill 文件投影，工具边界不重建文件投影。模型返回之后、审批等待点之前，只复查持久账号、Run/Thread 和 Agent 的使用权。账号或 Agent 失权时，Run 进入失败终态；所依赖的资源失权时，返回能力受限提示并继续执行可执行部分。

Context 准备阶段把 `"all"` 展开为当前执行用户可用的资源列表，固定列表与可用资源取交集，空列表保持为空。MCP 选择控制普通服务器，专属 MCP 只在所属插件加载成功后向模型开放。Agent 的知识库选择只能缩小用户已有的读取权限：Context 只保存归一化后的知识库 ID，知识工具在每次执行时按当前用户权限与会话选择重新解析，撤权后的资源不能继续读取，权限查询失败通过工具错误边界暴露，机制见[知识库与检索](./knowledge-base.md#agent-如何看到知识库)。Skill 选择控制说明目录和预加载，不授予工具能力；共享 Skill 的文件投影按用户授权生成，个人 Skill 位于 UserWorkspace。

资源快照只解决运行时“能看见哪些资源”。产生文件、知识库、MCP 或外部系统副作用的工具还要在执行处校验具体目标和当前身份。

## 插件激活与恢复

插件由部署代码注册，Agent 的 `plugins` 保存允许使用的 ID 列表，默认空且不支持 `all`。尚未激活时，插件只向模型提供目录和统一 `load_plugin` 工具；普通 Skill 仍使用摘要与文件读取，不产生激活副作用。

`load_plugin` 检查当前选择、入口包以及显式引用的共享 Skill 的读取权限，以及 MCP 的可用性和工具名称冲突。成功时在同一 `Command` 中写入入口正文工具结果和 `activated_plugins`；工具从下一次模型请求开始开放。拥有文件读取权限的用户可以通过沙盒阅读入口包内的说明；读取文件不会激活插件或开放业务工具。同批并发加载结果由平台 reducer 合并去重，不能依赖同批业务工具调用顺序。入口、配套说明、连接或工具名称冲突分别返回对应错误，不新增激活记录；重复成功加载可重新读取说明。仅由插件引入的辅助 Skill 摘要在插件有效激活后披露，独立选择的普通 Skill 保持原有披露方式。

`activated_plugins` 是平台统一的 PostgreSQL checkpoint 状态。恢复时继续使用记录，但有效能力还必须满足本次插件选择和当前资源授权；已有激活不提供永久权限。协作新会话继承原始插件选择，不继承激活记录或派生工具选择。对话压缩可能丢失入口正文，模型可重复加载；不需要额外保存 Skill 激活状态。

## 文件和 Memory

当前 Project 的 `workdir_path` 决定 Agent 的默认工作目录。同树会话共享 Project Workdir，各自拥有消息历史、Thread checkpoint、Run lease 与 heartbeat。Sandbox Runner 独立持有已提交命令的清理责任。Container 在同一会话跨 Run 复用临时环境，Cube 则在同一用户的多个会话间复用持久 VM。两种环境按实际活动回收，详见[沙盒生命周期](./sandbox.md#生命周期与并发)。

长期记忆默认关闭，用户已保存的开关选择继续生效。启用 `enable_memory` 后，Memory 中间件读取 `agents/MEMORY.md` 并提供 `remember_memory`：注入模型的记忆最多 24 KiB，文件上限 128 KiB，单次写入或替换的文本最多 4 KiB。文件不存在或内容为空时仍可写入第一条记忆。用户可在账户设置中切换开关，或点击“查看 Memory”进入个人空间并打开该文件。它是用户主动维护的参考资料，不是系统指令。写入要求当前用户、顶层 Run 和有效租约同时成立，并在用户级事务锁内原子更新文件。

写入内容超限或纠正时旧文本没有唯一匹配，`remember_memory` 会拒绝写入并保留原文件。工具审计和公开 API 都将这次调用标为 `failed`，模型仍可继续回答。重复添加已有内容时，工具返回 `unchanged`，本次调用成功。

Viewer、正式附件和 artifact API 通过持久化 Workspace/Workdir 读取文件，不连接 Agent execution runtime。上传建立隔离的 draft，接收事务通过附件行锁绑定 Input，统一准备函数写入 Workdir 并提交 ready 后清理临时来源；恢复循环调用同一准备与调度流程，回执读取或重放只读事实。Message 通过归属关系读取附件，不复制记录，取消排队保留正式文件。OCR 预解析与图片辅助处理只在产品 JWT 私有入口开放，Agent 的 OCR 工具继续按需读取 Workdir。图片与文件提交契约见[公开 API](../advanced/agents-public-api.md#图片与文件附件)。沙盒虚拟路径、Viewer scope、对象 URL 和宿主机路径在各自边界中转换，不能互相替代。

### 运行期间写文件 {#运行期间写文件}

Run 每次新建、改写文件或保存工具返回的图片时，worker 都要核对执行账号、Agent 使用权、会话、当前轮次、执行者和租约。应用终端用户还要核对所属账号。调用 `remember_memory` 还要求当前执行段属于顶层 Run，且记忆开关仍然开启。记忆开关不限制普通文件工具编辑 Workspace。编辑和记忆更新都会比对读取时的原文。原件已变动时，工具会放弃写入。

文件写入和取消共用会话与 Run 的数据库锁。取消或整树停止已经提交时，旧执行者不能开始新的写入。写入先取得锁时，取消会等待本次文件操作结束。worker 在发布文件前复查租约，租约已过期就放弃替换。关闭记忆开关也要等 `remember_memory` 完成本次写入。共享存储响应慢时，这些操作可能等待。取消不会撤回已发布的文件，也不会停止[已交给 Runner 的命令](./sandbox.md#对话后台命令)。网页保存的版本要求见[个人空间的文本保存](./sandbox.md#保存文件)。

## 线程阅读数据

公开内容通过 Session 或指定 Turn 的 `/items` 分页读取：数据库按授权作用域、公开身份和稳定顺序执行 limit+1，返回已消费的用户输入，以及已经公开的正文、工具参数和结果；pending 与 cancelled 输入只保留在 Input 中，不进入正式历史。公开 item 身份与 `output_index` 保存在 Message 元数据中，由 Turn 锁分配递增索引，实时流与历史读取复用同一 serializer。Session 提供当前概览，Turn 列表用来发现零消息轮次，指定 Turn 的详情按 `result_run_id` 读取最终输出；完整的 Model/Tool 审计由独立的管理员接口读取。

智能体删除或当前用户失去执行权限后，已有 Session 和消息保留，历史读取仍按用户与 APP 归属授权。页面独立加载历史和智能体详情，在原输入区显示“智能体当前不可用”，隐藏输入与审批入口，关闭消息交互、继续队列和压缩动作，标题保持原样；403/404 或详情 `can_run=false` 表示当前不可用，网络及服务错误显示独立的加载失败与重试。打开或重新激活会话时复核智能体详情，后端发送、恢复与压缩仍校验当前执行权限。

调试面板通过 `/api/v1/agents/sessions/{thread_id}/audits` 读取所属 Thread 的持久 Message 和 Run，仅允许没有 API Key、没有 APP 作用域的超级管理员使用。工具结果唯一保存在 `extra_metadata.output`，工具 Message 的 `content` 固定为空，接口文本和历史工具详情由同一工具结果转换器派生。Repository 返回最新 500 条的正序窗口，并用 `truncated` 标明截断。

## 用量统计

Dashboard 的 Token 趋势、会话审计和会话汇总都从 `AgentRun.token_usage` 累加，每个执行段只计自己的快照，Message 的旧用量元数据和线程累计快照不参与；恢复 Run 和协作子会话各计入一次。快照在运行结算时保存，执行中的用量可能还没上报，实时上下文面板读的是当前 LangGraph state，观察时点与已持久化的统计不同。Token 趋势按 Run 创建时间归入上海时区的十四个小时、日或周，排除未来记录、已删除会话、已删除用户及无法解析 Agent 的会话；会话审计只汇总所选会话的全部 Run，允许超级管理员检查历史归属；会话汇总沿用当前可见会话范围，其时间筛选只限制每日趋势，比较结果前须对齐会话范围和 Run 创建时间。

有上报的快照累加观测值，未上报保留 `null`；部分缺报返回已知部分并标记 `token_usage_complete=false`，全缺报不能显示成零，明确上报的零才是零消耗；没有运行的趋势区间返回零并显示无运行记录，会话没有 Run 快照时审计返回未知。“上报完整”只表示当前采集范围没有缺报，统计只覆盖主 Agent 模型调用，内部摘要、标题、来源标注、知识处理等独立模型调用不计入，供应商账单仍是费用对账依据。聚合与回归入口见 [Dashboard repository](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/system/repositories/dashboard.py) 和[真实 HTTP 用量回归](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_dashboard_usage.py)。

## 用户定时 Agent

worker 在一个 PostgreSQL 事务中领取到期任务，并保存这次触发的指令、原因、计划时间、目标模式和 Thread ID。同一事务把周期任务推进到下一次时间，或清空单次任务的下次时间，让它自然结束。一次性计划接受带偏移量的绝对时间，周期计划使用五段 cron 和 IANA 时区。页面手动试跑使用独立的触发记录和请求 ID。停机期间错过多个周期时合并为一次；同一任务已有未结束的执行时，沿用防重叠规则并记录跳过。

带 `check_script_path` 的计划在领取事务登记脚本检查作业，提交后由 ARQ 消费。worker 通过本人 Workspace 的有界文件接口读取 `.sh` 并核对摘要。沙盒在准备环境前和进程启动前复核执行许可。Container 使用一次性容器，出网遵循部署网络配置。检查命中后在计划行锁内登记触发并计次。暂停会撤销尚未登记触发的自动检查，即使随后恢复也不会补跑这些检查。保存计划时，脚本路径或内容摘要变化会撤销尚未登记触发的自动和手动检查。已经启动的脚本可能完成，撤销后会丢弃结果。暂停、截止时间和次数上限都保留已登记触发的派发。手动运行沿用检查与次数限制，可在暂停或自动排期结束时显式发起。

计划模块在领取和结算时判断适用的截止时间和次数上限。检查领取后遇到截止时间或次数上限，已领取的脚本可以执行，结果在结算时作废。

检查脚本每次独立判断条件。退出码为 0 且 stdout 有正文时登记触发。空白输出跳过，非零退出或超出输出上限记为失败。旧 `YUXI_CHECK_RESULT_V1` 输出会提示迁移。迁移时将命中结果直接写到 stdout，条件未命中时保持空输出。

每次实际投递使用触发 ID 幂等接收一条后台 Input，来源为 `scheduled_agent`。模型读到服务端写明的触发原因、计划时间和已保存指令。既有会话按 FIFO 接收 `follow_up`。恢复时先核对接收回执，已接收的 Input 始终关联原触发。复用专属会话或绑定当前会话时，人工待答、审批和暂停会推迟接收，恢复后按原触发重试。指定的当前会话归档、归属改变或权限失效时，历史保留失败原因。Redis/ARQ 在持久接收后负责派发。

计划域管理定义和执行位置，Agent 域负责会话与输入接收；指定当前会话时，后端从工具调用者解析本人、项目、智能体与活动根会话，页面按用户归属查询，Agent 工具进一步限定当前项目和智能体。`schedule_enabled` 保存用户开关，`status`、`stop_reason` 和下次时间反映当前可调度状态，截止时间内没有剩余排期时计划显示已结束。`GET /api/scheduled-tasks/{job_id}/runs` 按用户归属查询，支持 `kind=all|check|execution`、`limit`（1–100，默认 10）和非负 `offset`；命中并登记的记录归入执行视图，历史缺少阶段信息的记录保留在全部视图中。未知、其他用户及已软删除任务返回 404；新记录可能使相邻 offset 页移动，刷新从第一页重读。实现与验证见 [repository](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/schedules/repository.py) 和[HTTP 分页回归](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_scheduled_agent_history.py)。

## 源码和验证入口

实现入口是 [Context 与资源归一化](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/context.py)、[Run 执行与终态编排](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/runner.py)、[结算锁序与 Turn 终态](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/run_lifecycle.py) 和 [BaseAgent](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/base.py)；验证入口是[运行时上下文 unit](https://github.com/xerrors/Yuxi/tree/main/backend/test/unit/agents)、[PostgreSQL 投影验证](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_agent_state_projection_flow.py) 和 [Agent 主链路 E2E](https://github.com/xerrors/Yuxi/tree/main/backend/test/e2e)。修改配置、权限、模型可见输入、文件作用域或恢复语义时，同时验证对应的 unit、integration 或 E2E，并回读最终 state、消息、文件或协议结果。

# Assistant 开源实现与技术拆解调研

面向 Yuxi 的产品与工程维护者，研究 Assistant 如何在用户没有继续输入时发现值得做的事、推进已承担的责任、积累经验，并把结果交回用户。前置知识是普通工具调用和后台任务；本文属于源码调研，不是功能规格或已实现能力说明。产品价值的广泛比较见 [Assistant 持续价值调研](./assistant-value-and-triggers-2026-10-31.md)。

核查日期为 **2026-10-31**。完成标准是：辨认同名项目，沿触发入口、执行、持久化和交付追踪关键机制，审读有价值的技术笔记，并用上游源码校正其中的说法。没有部署竞品、运行其测试或接入真实邮箱，因此源码检查记为 `Inspected`，运行效果和成本数据为 `Not run`。建议与价值判断是分析，不是竞品效果实验，也不宣告 Yuxi 已具备相应能力。

## 触发机制：什么真正使下一轮运行开始

在这些实现中，常驻的 Gateway、后端进程或 worker 负责等待时间与事件；模型在宿主调用它时才运行。一次触发需要同时回答：谁登记条件、哪个进程等待、满足条件后怎样排入运行、给哪个会话什么输入、结束后怎样安排下一次。记忆文件提供上下文，调度与事件入口负责唤醒，两者必须接通才能产生后续行动。

基本链路可以表示为：

```text
用户要求 / 模型工具调用 / 系统默认配置
    → 保存安排、事件订阅或等待条件
    → 常驻进程等待计时器、外部事件或条件成立
    → 认领执行，选择会话，组装任务指令与事件内容
    → 调用智能体的一轮执行
    → 保存结果；交付消息；保留、更新或结束后续安排
```

最后一行是三个不同动作。保存运行结果不会自动登记下一次唤醒；发送一条通知也不必调用模型。下面按实际调用链解释这些区别，源码版本见后面的快照表。

### CopilotKit OpenDuet：模型主动预约下一次执行

`schedule_follow_up` 是直接体现持续跟进的入口：Bot 在当前工作中判断“需要稍后回来检查”，调用工具提供 `reason`、`instruction` 以及 `in_minutes` 或 `at`。这些工具已经装入本地工具加载器和远程工具回调，不是未接入的类型定义。[工具装配](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/index.ts)

实际链路是：

```text
模型调用 schedule_follow_up(reason, instruction, in_minutes / at)
    → store.schedule() 在 PostgreSQL work_items 写入 bot.wakeup 和 runAt
    → 后台 wakeUpSweep 每次结束后等待 5 秒，再扫描
    → queue.claim() 认领到期项目
    → 选择这个用户与 Bot 的默认直接会话
    → wakeUpInstruction() 重建“当时为何安排、现在继续做什么”的输入
    → runTurn() 运行下一轮，保存活动结果并结算这次预约
```

数据库中的预约使当前回复结束以后仍有后续入口。工具没有保存发起时的频道，runner 默认选择该用户与 Bot 的直接会话；执行器读取这个目标会话的历史，再加入预约原因和后续指令，沿普通 headless turn 执行工具和审批流程。在工具可用的运行中，Bot 还可以安排后续一次唤醒。[工具、持久化与 runner](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/agents/wake-up.ts)、[历史读取与回合执行](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/toolkit/src/run-turn.ts)

每个用户与 Bot 组合最多有 5 个未结算预约，滚动一天最多安排 20 次，时间范围为约一分钟至七天。这些限制约束连续预约的频率与数量，不证明长期任务一定完成。后台扫描等待的是上一轮扫描结束后的间隔；模型本身不在等待期间持续运行。[串行后台循环](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/work/loop.ts)

因此，这条路径中的下一次时间可以由模型根据当前工作确定。它与用户预先设定的重复 Routine、系统周期研究是并存机制；只介绍固定定时任务，会遗漏这种“当前回合决定稍后继续”的能力。只读 proactive 研究仍受自己的工具限制，不能从普通工具已装配推导出所有运行模式都能预约。

### nanobot Heartbeat：周期唤醒后，模型执行活动任务

该快照有完整的 Heartbeat 入口，默认启用、间隔 30 分钟。它复用 CronService，运行过程如下：

1. `nanobot gateway` 启动时注册名为 `heartbeat` 的受保护系统任务，并启动 CronService。
2. CronService 从保存的安排计算最近唤醒时间，使用 `asyncio.sleep()` 等待，到期后调用 `on_cron_job()`。这是宿主在等待，期间没有为这次等待持续请求模型。
3. Heartbeat 分支读取工作区 `HEARTBEAT.md` 的 `Active Tasks`。文件不存在、没有活动条目、没有可用投递会话等情况下，提前退出。
4. 有任务时，把任务正文与“执行这些检查”的指令组成输入，调用 `agent.process_direct(..., session_key="heartbeat")`，进入普通智能体处理链。它使用专门的 Heartbeat 会话，不是隐含继续最近一条主对话。
5. 模型产生非空回复后，再调用 evaluator 判断结果是否值得通知。消息工具在本轮被禁止直接投递，结果通过这个出口；evaluator 失败时保持静默。这与“根本没有执行模型”是两个情况。
6. CronService 记录运行状态，为重复安排计算下一次时间并重新设置计时器。活动任务仍在文件中时，后续 Heartbeat 可以再次处理；模板要求移除已完成任务。

入口与条件来自 [gateway_runtime](https://github.com/HKUDS/nanobot/blob/main/nanobot/cli/gateway_runtime.py)，等待与重设来自 [CronService](https://github.com/HKUDS/nanobot/blob/main/nanobot/cron/service.py)，默认值来自 [HeartbeatConfig](https://github.com/HKUDS/nanobot/blob/main/nanobot/config/schema.py)，活动任务规则来自 [HEARTBEAT 模板](https://github.com/HKUDS/nanobot/blob/main/nanobot/templates/HEARTBEAT.md)。模板的活动清单为空：默认启用的是后台时钟，实际运行模型还需要任务内容与可用投递会话。这些是源码检查，未实际启动 Gateway 验证。

调用 `process_direct` 后，输入进入会话锁和 `_process_message`；上下文构建器提供身份、工作区说明、记忆与 Skills。指定 `session_key="heartbeat"` 表示选择该运行的会话历史，不能据此假定它拥有用户最近主聊天的完整上下文。[执行入口](https://github.com/HKUDS/nanobot/blob/main/nanobot/agent/loop.py)、[上下文构建](https://github.com/HKUDS/nanobot/blob/main/nanobot/agent/context.py)

### Cron 与 Heartbeat：同一计时基础，不同任务约定

nanobot 的普通定时任务由模型的 `cron` 工具写入安排，支持指定时刻、间隔和 cron 表达式，并绑定任务来自的会话。Heartbeat 则是系统预置的周期任务，读取可编辑的活动清单；用户无需为每个清单条目创建独立时钟。前者适合“每天八点给我一份报告”，后者适合“周期检查，有值得报告的变化再告诉我”。Heartbeat 的周期检查不承诺用户指定的精确执行时刻。[cron 工具](https://github.com/HKUDS/nanobot/blob/main/nanobot/agent/tools/cron.py)、[自动化说明](https://github.com/HKUDS/nanobot/blob/main/docs/automations.md)

工具调用成功保存安排，才建立未来唤醒。仅把“明天提醒”写进普通记忆，或在回复中承诺“我会继续关注”，没有建立这条链路。模型也不是在任何运行里都能无限登记下一轮：该快照的 `cron` 工具拒绝带 `_cron_trigger` 标记的普通会话绑定 cron 回合新增任务；Heartbeat 的 `process_direct()` 没有这个标记，不能把这项限制扩大解释为 Heartbeat 也被禁止新增任务。

### nanobot 子任务结果：内部事件让主智能体接着处理

异步子任务结束后，若启用了 announce、没有抑制结果公告且父会话仍有效，`_announce_result()` 把结果封装成 `channel="system"` 的内部输入，携带原会话标识并调用 `bus.publish_inbound()`。主循环消费事件并放入该会话的队列：主任务仍在执行时可以接收途中注入；空闲时可以把结果作为后续输入重新执行。无需等待下一次 Heartbeat，也无需用户再问一次。[结果发布](https://github.com/HKUDS/nanobot/blob/main/nanobot/agent/subagent.py)、[入站分发与回合构建](https://github.com/HKUDS/nanobot/blob/main/nanobot/agent/loop.py)

这里有一条真正指向主模型的执行入口，因而能与“后台子任务自己完成并发出一条通知”区分。公告可能因停止或会话失效被抑制，不能把每次子任务终态都当作必然新增一个主回合。

### OpenMausBot：定时、应用事件和条件等待分别进入队列

服务端完成初始化并开始监听后，会启动 RoutineManager、WaitManager 和主动服务；应用事件管理器另行启动。下表中的“检查周期”是宿主检查状态的频率，不是调用大模型的频率。[启动装配](https://github.com/milind-soni/OpenMausBot/blob/main/server/index.ts)

| 入口 | 谁等待什么 | 怎样进入下一轮模型执行 |
|---|---|---|
| 普通定时任务 | RoutineManager 启动时检查一次，之后每 10 秒扫描到期安排 | 持久化 queued 运行 → 等待 Bot 可执行 → 选择或创建线程 → `options.startTurn()` → 宿主 `startTurn()` → 执行适配器 |
| 默认日常观察 | 系统在符合条件的个人安装中创建普通 Routine，默认每 15 分钟检查邮件、日历和运行结果 | 到期先运行代码检查，返回 `result.run` 时才生成模型任务；计时扫描与完整模型运行有不同门槛 |
| 已连接应用的事件 | AppTriggerManager 向连接服务长轮询事件，按订阅、过滤条件与事件 ID 处理 | `receive()` → `runs.enqueue()` → `enqueueWebhook()` 保存运行 → 安排立即调度 → 同一 `startTurn()` 路径 |
| 文件、进程、页面或其他 Bot 的条件 | 模型调用 `wait_until` 保存条件；WaitManager 每 5 秒检查到期记录，页面检查另有至少 60 秒间隔与退避 | 条件满足先发布状态；只有保存了 `follow_up` 才调用 `followUp()` 排入新运行；没有后续指令时只通知 |

各入口可追到 [RoutineManager](https://github.com/milind-soni/OpenMausBot/blob/main/server/routines.ts)、[默认观察的创建](https://github.com/milind-soni/OpenMausBot/blob/main/server/host/proactive.ts)、[应用事件管理器](https://github.com/milind-soni/OpenMausBot/blob/main/server/app-triggers.ts)、[事件连接客户端](https://github.com/milind-soni/OpenMausBot/blob/main/server/app-trigger-broker.ts)、[WaitManager](https://github.com/milind-soni/OpenMausBot/blob/main/server/waits.ts) 和 [等待后的交付与继续执行](https://github.com/milind-soni/OpenMausBot/blob/main/server/wait-host.ts)。

应用事件有部署限制：该快照的装配仅在 `connectionMode === "managed"` 且有连接服务访问配置时开放 app_event；用户自带 Composio key 的 self-hosted 模式没有开放这个入口。需要另行评估定时任务或 webhook 路径，不能从源代码存在推断所有自托管部署都能接收应用事件。[应用事件宿主装配](https://github.com/milind-soni/OpenMausBot/blob/main/server/app-trigger-host.ts)

例如“构建完成后分析结果”：当前回合调用 `wait_until`，保存进程结束或文件出现的条件，并明确 `follow_up`；当前执行可以结束，普通代码继续监测；条件成立后，宿主把后续指令排入模型运行。没有 `follow_up` 的等待只完成状态通知。工具契约要求后续指令来自用户要求，并提供时限及取消入口。[wait_until 定义](https://github.com/milind-soni/OpenMausBot/blob/main/server/drivers/agents-wait-tools.ts)

另一条创建链路是模型调用 `trigger`，明确选择 schedule、webhook、app_event 或 limit_reset，服务端创建对应记录。模型负责把当前要求翻译成可执行条件，后台管理器负责等待和触发；自然语言承诺本身不会替代记录。[trigger 工具分发](https://github.com/milind-soni/OpenMausBot/blob/main/server/drivers/agents-call-triggers.ts)

### Anil Open Duet：后台轮询与 webhook 都进入 send_turn

FastAPI lifespan 创建后台协程，持有调度权的进程循环执行 `RoutineScheduler.tick()`；默认每轮结束后等待 5 秒。tick 认领到期事项、启动 queued 运行并跟踪活动运行。`_start()` 创建任务线程，组合保存的指令，再调用 `ThreadRuntime.send_turn()`；后者创建实际执行任务。这给出了从后台时钟到模型执行的完整入口。[启动与循环](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/main.py)、[周期实现](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/core/background.py)、[默认间隔](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/core/config.py)、[调度与执行交接](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/services/routine_service.py)

Webhook 是另一种外部来源：HTTP 入口认证后，`accept_webhook()` 把负载与任务指令保存为 queued 运行，再调用 `scheduler.kick()` 请求尽快调度；非调度持有者只负责入队，由持有者拾取。最终仍进入上述 `send_turn()`，不要求用户再次发消息。[Webhook 入口](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/routers/hooks.py)、[ThreadRuntime](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/services/thread_runtime.py)

### 哪些相似概念不能直接算成一次自主唤醒

- **运行租约心跳**：Anil 的 `ThreadRuntime._heartbeat()` 更新正在运行的 Turn 的存活信息，不创建新的智能体回合；它与 nanobot 的主动 Heartbeat 不同。
- **通知发布**：直接写入完成消息或未读标记，不证明主 Assistant 已重新运行并理解了结果。只有能继续追到执行入口，才能称为接续工作。
- **记忆召回**：OpenClaw 的 StandingIntent 在合适的用户回合构建提示时注入内容，它等待已有回合，不独立唤醒后台模型。具体条件见下文对应小节。
- **回合后的复盘或空闲延迟**：Hermes 的自动复盘首先要有满足门槛的已完成回合；等本机空闲只决定已登记复盘何时运行，不能推导出“空闲时会无条件自主找事做”。
- **Heartbeat 功能迁移**：OpenClaw 将旧 monitor 迁入普通 Automation jobs，周期主动检查仍由具有时间安排的任务承载。组件改名不表示周期唤醒消失。[迁移说明](https://github.com/openclaw/openclaw/blob/main/docs/gateway/heartbeat.md)

这些实现支持的持续性可以拆成两个可检查事实：**宿主能在没有新用户输入时开始下一轮；当前轮能通过获准的工具留下未来轮次需要的条件与上下文。** 不同产品支持的登记方式、自动运行权限和恢复保证不同，应分别沿源码核对。长期目标是否被正确推进，还需检查每轮实际任务与产物，不能由“计时器仍在运行”推断。

## 选中了哪些项目，为什么不是同名仓库

Star 数来自核查日 GitHub 仓库 API，代表关注度，不证明实现质量、留存率或实际使用规模。六个纳入项目在核查时均未归档，最近推送均在 10 月 28—31 日；仓库创建时间不等于当前产品形态的发布时间。

| 仓库 | Star 快照 | 阅读定位 | 源码快照 |
|---|---:|---|---|
| [Anil-matcha/open-duet](https://github.com/Anil-matcha/open-duet) | 6,405 | 重点：有状态的例行任务、可信静默、记忆维护 | [87d71d7](https://github.com/Anil-matcha/open-duet/commit/87d71d7055ddd79d5db6f43f4cd56a7c9873c6dd) |
| [milind-soni/OpenMausBot](https://github.com/milind-soni/OpenMausBot) | 9,115 | 重点：README 标明曾用名 OpenGrokBot；主动观察、结果回主对话 | [b964f90](https://github.com/milind-soni/OpenMausBot/commit/b964f90d57162ba101194549a292aa8ce8dc0864) |
| [CopilotKit/OpenDuet](https://github.com/CopilotKit/OpenDuet) | 1,687 | 补充：与上一款 Open Duet 不同；主动研究、持续职责 | [677e0fc](https://github.com/CopilotKit/OpenDuet/commit/677e0fcd148d80b99dd788c6d6f9c1c9f40a72db) |
| [openclaw/openclaw](https://github.com/openclaw/openclaw) | 393,515 | 对照：自动化入口和面向未来的意图 | [2464bd8](https://github.com/openclaw/openclaw/commit/2464bd85e0bc2927701c3147bf3dfc6993daaae3) |
| [NousResearch/hermes-agent](https://github.com/NousResearch/hermes-agent) | 258,994 | 对照：学习何时发生，记忆与方法如何分开 | [f0888d7](https://github.com/NousResearch/hermes-agent/commit/f0888d77bf606ea5c96738d4deecbc0503f96bb1) |
| [HKUDS/nanobot](https://github.com/HKUDS/nanobot) | 49,697 | 对照：增量记忆整理和可检查的文件变更 | [8b37976](https://github.com/HKUDS/nanobot/commit/8b37976d36c2812c62b464321e729a88872b60f9) |

精确同名的 [Anil-matcha/open-grok-bot](https://github.com/Anil-matcha/open-grok-bot) 只有 15 Star，没有作为用户所指的高关注项目。[letta-ai/lettabot](https://github.com/letta-ai/lettabot) 为 325 Star，已经归档，说明中指向 Letta Code channels/schedules，也没有作为现行实现代表。CopilotKit 项目关注度较低但机制有独立价值，保留为补充，并未将它与 Anil 的项目合并介绍。

下文源码链接按仓库规范指向 `main`，便于继续阅读；**本文结论对应表中的提交快照**，不是对未来主分支的保证。外部技术笔记只提供阅读线索和作者观点，具体实现以对应快照为准。

## OpenMausBot：先发现变化，再决定是否值得启动智能体

最值得读的是维护者写的 [Proactive routines](https://github.com/milind-soni/OpenMausBot/blob/main/docs/proactive-routines.md)。它把日常主动服务做成一条普通 Routine，名称为 “Keep an eye on my day”，复用既有任务引擎。默认观察任务的归属由 [proactive-owner](https://github.com/milind-soni/OpenMausBot/blob/main/server/host/proactive-owner.ts) 管理；初始化记录使用户暂停或删除后的选择能够保留，不能把“默认主动”理解为每次启动都重新创建。

### 唤醒条件与成本控制

链路是：检查时间到达 → 普通代码读取新增邮件、近期日历和已结束任务 → 过滤已经处理的项目 → 可以直接判断的提醒生成卡片 → 需要判断的增量合并成一次智能体运行。没有新内容时不创建完整智能体运行。可选 helper 模型仍可能参与提取或分流，因此“没有完整运行”不等于所有配置下都零模型成本。[routine-checks](https://github.com/milind-soni/OpenMausBot/blob/main/server/host/routine-checks.ts)

默认检查间隔为 15 分钟，自动检查在启动后先等 2 分钟。进入检查后，智能体分支另受每条 Routine 滚动 24 小时最多 24 次自动检查运行、已有任务进行中和失败退避等限制。运行失败退避从 15 分钟倍增至 4 小时，并带抖动；确定性的提醒和简报检查不受这些智能体分支门槛限制。[检查入口](https://github.com/milind-soni/OpenMausBot/blob/main/server/routines.ts)、[routine-check-pacing](https://github.com/milind-soni/OpenMausBot/blob/main/server/routine-check-pacing.ts)

这套实现把**感知新情况、花费模型预算、打断用户**设为三个不同的决策。需要智能体判断的新邮件先暂存，在接受处理结果后提交游标；读取失败保存问题并保留重试机会。仓库的测试覆盖“无变化不运行”“结果接受后才推进”“失败后重读”等分支；这里只审读，未执行。[检查逻辑及测试](https://github.com/milind-soni/OpenMausBot/blob/main/server/host/routine-checks.test.ts)

### 后台做完，怎样回到日常对话

后台任务有独立执行线程，报告通过 `automation-reports` 回到主对话。主对话正忙时推迟交付，报告先保存为 pending；恢复时重新 flush，以任务运行 ID 识别已经发布的结果，再写消息、未读状态和通知。这比只在任务列表把状态改成“完成”多走了一步：用户可以在原有关系里继续处理成果。[automation-reports](https://github.com/milind-soni/OpenMausBot/blob/main/server/automation-reports.ts)

该报告通道也有一个值得比较的局限：末行匹配 `NOTHING NEW`，或没有文本与附件，可以被判为静默。它表达模型选择不报告，不单独证明所有应读资料都成功读取。不能把它与下一节 Open Duet 的来源覆盖检查视为同一强度的机制。

### 主动工作与记忆的边界

无人值守的 read-and-draft 运行由服务端限制工具和路由：只能读取限定应用，或在检查交来的邮件线程中为对应接收者创建回复草稿；不能因此获得发送、删除、浏览器或任意持久写入权限。这类运行也不进入普通记忆采集，避免把外部邮件中的内容误作用户的长期偏好。[read-and-draft](https://github.com/milind-soni/OpenMausBot/blob/main/server/read-and-draft.ts)

普通对话的学习则在安静窗口或累计若干轮后批量处理，候选分为偏好、事实、决定和结果。关于用户的偏好与事实要求用户原话作为证据，区分问题、假设与真实偏好；决定与结果允许使用经核实的智能体内容。整理流程另行处理重复和失效内容，并检查文件是否被并发修改。它承担的是“下一次少让用户纠正一次”的责任。[memory-capture](https://github.com/milind-soni/OpenMausBot/blob/main/server/memory-capture.ts)、[memory-upkeep](https://github.com/milind-soni/OpenMausBot/blob/main/server/memory-upkeep.ts)

**价值分析：**这个实现把“有人替我留意”落实为少量变化驱动的工作，再接回主对话。效果是否成立，还取决于读取覆盖、判断准确率和交付质量；源码中的节流与去重不能证明用户一定觉得提醒有用。

## Anil 的 Open Duet：持续承诺必须有可核查的执行记录

这个项目的 [架构说明](https://github.com/Anil-matcha/open-duet/blob/main/docs/ARCHITECTURE.md) 描述了 FastAPI、桌面或 Web 界面、不同模型执行适配器和持久化运行链路。它的单所有者使用假设与 Yuxi 的多用户平台不同；可以借鉴行为契约，不能直接搬用权限和部署边界。

### 一个安排与它的每次执行分开保存

`Routine` 保存指令、时区、下次运行、暂停状态、运行限制和是否允许静默；`RoutineRun` 保存某次安排的运行状态，触发来源包括 schedule、manual、webhook 和 retry。数据库对“同一 Routine 的同一个计划时刻”以及重试归属设置唯一约束。[数据模型](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/db/models/routine.py)

调度器在事务内认领到期事项，更新下一次计划，提交后交付工作。离线期间错过的安排会记录 missed；超过补跑窗口不执行；上一轮仍在运行时记录 skipped；新的周期可以取代尚未执行的旧重试。PostgreSQL 部署另有调度领导锁。它没有把“恢复在线”解释为无限补齐所有过期任务。[RoutineScheduler](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/services/routine_service.py)、[scheduler_lock](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/core/scheduler_lock.py)

### 什么情况下才能说“已经检查，没有新情况”

这是本次最有价值的实现细节之一。任务运行可以通过受约束的工具请求 `no_change`，最终是否静默由服务层核验。仅回复一个特殊词，或返回空文本，不足以获得该结果。

`_verified_no_change` 核查：明确请求无变化；存在配置的读取来源；每个指定工具和账号都有完成且覆盖完整的读取回执；没有未决审批、错误、其他外部动作、附件或需要呈现的正文。明确的 `source_failed` 不会被后来的 `no_change` 覆盖。只在用户启用 quiet reporting 的计划运行中隐藏符合条件的报告；手动执行等路径仍有结果反馈。[核验与结算实现](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/services/routine_service.py)

已有负向测试专门检查：部分来源失败、未知覆盖、截断或分页不完整、等待问题、执行引擎失败，以及重载后重复完成通知。这些测试表明维护者把“不能静默”的边界写成了可执行案例，但本调研未运行它们。[test_routine_quiet](https://github.com/Anil-matcha/open-duet/blob/main/backend/tests/services/test_routine_quiet.py)

这个机制证明的是**配置来源的读取回执满足条件**。它仍不能证明模型没有漏掉语义上的重要事项，也不能证明配置的来源足以覆盖整个用户目标。值得借鉴的产品区分是：“没有值得报告的新情况”“资料没有读全”“任务失败”，三者不能都表现为没有消息。

### 记忆采集与记忆整理有不同的时间尺度

普通对话结束后进入采集缓冲，默认安静约两分钟或累计六轮触发一次批处理；被停止、失败，以及例行任务、webhook 等自动运行不按普通用户对话采集。不同执行引擎的 helper 模型支持不同，不具备支持时不能假定自动采集仍然发生。[memory_capture](https://github.com/Anil-matcha/open-duet/blob/main/backend/app/services/memory_capture.py)、[Memory 文档](https://github.com/Anil-matcha/open-duet/blob/main/docs/MEMORY.md)

整理是另一条较慢的链路：文档规定在本地凌晨三点之后且空闲时做日常维护，归档过期信息、清理重复和处理矛盾，并限制单次改动量、保留可撤销记录。文档也承认强制退出可能丢失尚未保存的采集缓冲；这是桌面应用的实际边界，不能从“有记忆”推断出每一轮都持久可靠。

**价值分析：**这款实现的长处是让一次长期承诺可以解释：什么时候应该执行、哪次错过了、为何没有通知、哪些资料读到了。用户的信任来自这些可核查差别，而非后台一直有运行日志。

## CopilotKit OpenDuet：主动建议与已承担的职责有两条链路

这个项目依赖 CopilotKit Intelligence 保存线程与记忆，启动需要对应配置；开源界面和编排代码不等于所有依赖都可以独立部署。分析它时需要把这项部署条件算进去。[README](https://github.com/CopilotKit/OpenDuet/blob/main/README.md)

### 晨报的入口不一定是服务器闹钟

`useMorningBrief` 的入口是用户当天打开对话，前端用本地日期构造认领键，检查用户是否已经输入或开始工作，再请求服务端认领和运行。它是“回来时主动迎接”的机制；仅根据晨报宣传，不能推断这个入口在用户从未打开页面时也会每天固定时刻运行。独立的 Routines 是另一套安排。[前端入口](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/app/src/components/shell/morning-brief.tsx)、[服务端认领](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/channels/morning-brief.ts)

### 先找值得做的事，再让用户开始

主动研究按设置的间隔运行：上次运行成功时，从其启动时刻开始读取；首次运行或上次失败时，回看最近 24 小时。因此它没有提供任意长故障后的连续补查保证。未处理建议及近期隐藏建议也会提供给模型，以减少重复。模型只读获准资料，生成持久化建议；有新建议才尝试在主对话发起 check-in。研究工具可以形成有来源的记忆候选，必须关联本轮成功的工具读取记录。[proactive engine](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/proactive/engine.ts)

研究、check-in 和正式任务有不同能力：研究只读；check-in 只能展示已记录的建议；用户选择 Start 后再进入正式任务。工具分发器根据运行来源执行限制，并在工具调用时重新检查可读分类。这使“发现一封值得回复的邮件”和“有权发送回复”保持独立。[restriction](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/proactive/restriction.ts)

这里也有明确的实现取舍：主对话忙或无法启动时，check-in 会被跳过，建议仍留在 Tasks 和已交付通知中；它并不像 OpenMausBot 那样在这段代码中保证稍后重试主对话报告。标题规范化后的精确比较和提示里的去重要求，也不等于已经证明语义重复全部消除。

### 持续职责比“记住一句话”多了哪些东西

`Responsibility` 独立保存指令、成功条件、事件订阅、所有者、对话、active/paused/completed 状态、进度与最近结果。事件携带来源和外部 ID。服务端验证归属后，在同一事务中记录事件、匹配仍有效的职责、创建运行并加入工作队列；重复事件按所有者、来源、外部 ID 去重。执行前还会重新检查职责状态，避免暂停后已经排队的事件继续推动工作。[types](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/responsibilities/types.ts)、[store](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/responsibilities/store.ts)、[triggers](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/server/src/responsibilities/triggers.ts)

因此，持续职责可以表达“直到发布完成，关注相关事件并推进下一步”，记忆则主要表达“知道哪些背景”。事件类型声明也不等于每种第三方服务已经在部署中连通；真实可用性仍取决于注册、权限和入口装配。

普通 Routines 复用持久工作队列，由 worker 执行；文档说明错过过久的时刻不补跑、连续失败达到限制后停用，并通过调度心跳暴露 worker 不在线的情况。这部分将“承诺仍有效”和“执行基础设施仍可用”区分开来。[Routines](https://github.com/CopilotKit/OpenDuet/blob/main/openbot/docs/routines.md)

**价值分析：**主动研究负责提出用户尚未想到的机会，持续职责负责兑现已经交代的工作。两者可以使用同一个 Assistant 身份，但用户预期、行动权限和完成标准不同。

## Hermes、nanobot 与 OpenClaw：学习和未来意图怎样进入下一次行动

### Hermes：复盘有触发门槛，学习产物是记忆与方法

Hermes 将简短事实与用户信息放进受长度预算约束的记忆，较长的方法放进 Skills，需要时再读取，历史细节可以通过会话搜索找回。默认记忆与用户信息预算分别为 2,200 和 1,375 字符，可配置。会话开始时注入的是冻结快照，之后文件写入立即持久化，但不会自动改写该会话的系统提示；工具响应可以返回当前状态。这是缓存稳定与信息新鲜度之间的明确取舍。[官方记忆说明](https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/features/memory.md)、[memory_tool_store](https://github.com/NousResearch/hermes-agent/blob/main/tools/memory_tool_store.py)

“每轮结束都自动学习”不够准确。源码中，记忆提醒按配置的对话轮数计数，技能复盘按工具迭代计数；结束时还要求有最终回复、未中断、未禁止后台复盘，再启动相应复盘。自动委派运行与后台功能开关也有门槛；cron 明确设置 `skip_background_review=True`。用户显式请求 refine 则走不同条件。[turn_context](https://github.com/NousResearch/hermes-agent/blob/main/agent/turn_context.py)、[turn_finalizer](https://github.com/NousResearch/hermes-agent/blob/main/agent/turn_finalizer.py)、[run_agent](https://github.com/NousResearch/hermes-agent/blob/main/run_agent.py)、[cron scheduler](https://github.com/NousResearch/hermes-agent/blob/main/cron/scheduler.py)

对受管理的本地 llama-server，自动复盘可以等机器空闲，合并同一会话的待处理快照；这是尽力执行的内存队列，不能当成崩溃可恢复的任务系统。复盘使用对话快照，并限制可用工具，记忆与 Skill 的写入有独立管理入口。[review_idle_queue](https://github.com/NousResearch/hermes-agent/blob/main/agent/review_idle_queue.py)、[background_review](https://github.com/NousResearch/hermes-agent/blob/main/agent/background_review.py)

它的“成长”主要是保存事实、纠正与可复用步骤，影响未来提示和工具使用，并非更新模型权重。是否真正学会，应观察下一次相同场景是否减少错误或探索步骤，不能只数生成了多少 Skill 文件。

### nanobot：整理要有消费进度，失败不能假装已经读完

nanobot 将增量历史保存为 `history.jsonl`，用 dream cursor 记录已经整理到哪里。Dream 默认每两小时运行；没有待处理批次就退出，有内容则启动临时会话和限定工具整理核心文件。正常完成后才推进游标；中断或失败保留游标。真实文件差异用于 Git 审计，进度游标自身的变化不作为语义记忆变更。[MemoryStore](https://github.com/HKUDS/nanobot/blob/main/nanobot/agent/memory.py)、[Dream 调用与完成处理](https://github.com/HKUDS/nanobot/blob/main/nanobot/cli/gateway_runtime.py)、[配置](https://github.com/HKUDS/nanobot/blob/main/nanobot/config/schema.py)

这里还要注意一个边界：整理未正常完成时也可能已经改了部分文件，finally 中仍会记录实际变更；“不推进游标”不等于撤销所有写入，更不等于整个整理事务原子成功。这为 Yuxi 提供的启发是同时检查输入消费进度和真实产物，而不是只看模型总结。

### OpenClaw：面向未来的记忆需要触发范围和退出条件

当前仓库把旧 Heartbeat monitor 迁移成普通 Automation job；后台命令、任务、hook 和重启后的接续使用正常会话执行，不要求启用周期监控。迁移保存身份、历史与用户选择，删除默认安排后不会因为重启而重新出现。较早文章中的 Heartbeat 参数和行为必须按版本阅读。[Heartbeat migration](https://github.com/openclaw/openclaw/blob/main/docs/gateway/heartbeat.md)

另一项更贴近持续助理的实现是 `StandingIntent`：保存“遇到某种情况时要做什么”的意图，包含触发关键词、会话或频道范围、创建者、有效期、冷却和最多触发次数。入口仅在符合条件的用户回合构建提示前匹配，将仍 armed 且未过期的相关记录注入上下文，并更新触发计数；达到次数上限后结束本条提醒。这个计数不证明用户目标已经完成，也不能单独感知外部变化或代替定时安排。[提示构建入口](https://github.com/openclaw/openclaw/blob/main/extensions/memory-core/index.ts)、[意图数据模型](https://github.com/openclaw/openclaw/blob/main/extensions/memory-core/src/standing-intents-model.ts)、[匹配与生命周期](https://github.com/openclaw/openclaw/blob/main/extensions/memory-core/src/standing-intents-kernel.ts)

**综合分析：**事实记忆回答“我知道什么”，Skill 回答“我知道怎样做”，持续职责回答“我还欠用户什么”，未来意图回答“遇到什么情况应该想起来”。这四种信息可以相互引用，但不能仅靠一个越来越长的 `MEMORY.md` 获得相同的触发与结束语义。

## 哪些技术拆解值得读，读完怎样校正

优先选择能给出文件或函数入口、解释时序与取舍、说明版本和证据范围的文章。维护者笔记最适合追实现；独立作者有助于建立整体认识，但引用多不代表已经验证过行为。下面记录实际审读的部分与用途，不把第三方推测升级为源码事实。

| 阅读材料 | 有价值的部分 | 源码核对或阅读边界 |
|---|---|---|
| [OpenMausBot：Proactive routines](https://github.com/milind-soni/OpenMausBot/blob/main/docs/proactive-routines.md)，维护者设计笔记 | 从用户日常的一次检查，一直解释到节流、简报、草稿和失败；最适合先读 | 已追到 `routine-checks`、pacing、报告和受限执行路径；运行质量仍未实测 |
| [Open Duet：Routines](https://github.com/Anil-matcha/open-duet/blob/main/docs/ROUTINES.md) 与 [Memory](https://github.com/Anil-matcha/open-duet/blob/main/docs/MEMORY.md)，维护者说明 | 承诺怎样成为持久执行；静默需要什么证据；采集与日常整理为何分开 | 已核对运行模型、调度、静默负向测试、记忆采集；没有执行这些测试 |
| [01o00o10：OpenClaw 源码解析 09，记忆、Skills 与长期自动化](https://www.cnblogs.com/01o00o10/articles/23276857)，独立源码笔记 | 把记忆、方法和自动化分别追到实现入口，提醒读者关注可用性与来源 | 适合作为源码阅读地图；关于当前触发机制仍以 OpenClaw 快照中的 Automation 和 StandingIntent 为准 |
| [Hongliang Lu：A Deep Dive into OpenClaw](https://auroralhl.github.io/blog/2026/openclaw-deep-research/)，独立架构长文 | 重点阅读 Gateway 与智能体循环、会话队列、记忆和 Heartbeat 部分；帮助理解外围运行系统怎样支撑模型 | 没有把整篇所有配置逐项验证。较早的 Heartbeat 描述已经不能直接套用到本次快照 |
| [Use Apify：Hermes Learning Loop](https://use-apify.com/docs/self-hosted/ai-assistants/hermes-agent/learning-loop-and-skills)，第三方操作笔记 | 更正记录很有价值：作者撤回了置信度阈值、向量技能检索等说法，也承认提速数据只有单次实验 | 开头“每轮 fork”仍过度简化；本次源码有轮数、工具迭代、运行类型和开关条件。不能照搬该站其他旧文章的配置或性能数字 |
| [积墨 AI：如何让 AI Agent 真正主动起来](https://www.jimo.studio/blog/how-to-make-ai-agents-truly-proactive-a-three-dimensional-analysis-of-identity-data-and-memory/)，产品分析 | 身份、持续可获取的数据与记忆，提供检查产品缺口的三个角度 | 作为分析框架阅读，不作为调度器、权限或持久化已经实现的证据 |

另读了 [苏米客的 Grok Bot 拆解](https://www.xmsumi.com/detail/4364)。其中涉及隐藏提示、内部比例与闭源运行结构的说法，页面没有提供本次可复现核对的一手实现，因此没有用于确认 Grok Bot 的内部架构，也没有把它当成 OpenMausBot 的实现说明。对这类材料，适合提取待验证的问题，不能据此作工程选型。

推荐阅读顺序是：OpenMausBot 的主动服务链路 → Open Duet 的静默与记忆章节 → Hermes 的复盘源码 → OpenClaw 的当前意图实现。独立长文用于建立关系，维护者文档用于理解取舍，最后回到函数和持久状态核对条件。

## 对 Yuxi 的启发：让一项真实责任持续产生结果

以下是基于源码的设计建议，尚未作为功能规格采纳。Yuxi 当前执行和持久化边界见 [智能体运行机制](../../mechanisms/agent-runtime.md)，以对应源码为准；实现应复用既有持久队列和结果归属。

### 不同触发时机分别带来什么价值

| 触发时机 | 应先做的判断 | 用户得到的价值 | 应停止或保持安静的条件 |
|---|---|---|---|
| 用户明确交代一项长期责任 | 目标、成功条件、有效期、可读来源与动作范围是否明确 | 不必自己记得回来催促 | 用户暂停、撤销或目标完成 |
| 已委派任务结束、受阻或请求输入 | 读取该次执行的权威结果，与未完成责任关联 | Assistant 接住结果，提出下一步或明确需要用户补什么 | 已交付同一结果、任务已被替代 |
| 定时检查或来源出现增量 | 来源是否读全，增量是否影响目标，是否值得调用模型 | 减少反复查看资料的成本 | 无相关变化；读取失败应记录失败，不能冒充无变化 |
| 用户回来打开页面 | 是否有尚未交付的相关结果，用户是否已经开始输入 | 快速恢复上下文，知道真正要处理什么 | 没有增量，或会打断正在进行的工作 |
| 用户纠正做法或确认一个结果 | 是临时要求、长期偏好，还是可复用方法；依据是什么 | 下一次少解释、少纠错 | 证据不足、被后续指令替代 |
| 对话空闲或积累待整理历史 | 是否有未消费内容，当前模型与工具是否适合整理 | 保持长期信息简洁、可追溯 | 没有新内容；失败保留消费进度 |
| 新输入命中将来意图 | 范围、时效、冷却和次数是否仍允许触发 | 在相关时刻想起尚未兑现的承诺 | 已完成、过期、取消或重复触发 |

表中“触发”并不都要创建一个智能体运行。任务终态可以先用代码读取和去重；简单到期提醒可以直接生成；只有需要理解关联与决定下一步时再调用模型。通知也应在结果就绪后独立判断，而不是启动一次后台运行就发一条消息。

### 用一个连续场景检查“生命力”

例如用户说：“在周五交付前，帮我跟进这份方案，材料变动或执行受阻时告诉我。”一个有价值的 Assistant 应当形成以下可观察过程，而不是只回答“我会关注”：

1. 保存有限期的责任，确认关注哪份材料、哪些执行结果以及怎样算交付完成；第一次给出有用的检查结果，建立共同基准。
2. 子任务完成时，读取该次结果和产物，与基准比较。材料没有变化时保存检查记录；读不到材料时显示检查受阻。
3. 发现某项决策与材料冲突时，给出具体证据、影响和可执行的下一步；权限允许时准备修订草稿，需要确认的外部动作仍等待用户。
4. 用户纠正“只提醒影响结论的变更”，保存有来源的筛选偏好，后续同类小变动不再反复打扰。
5. 主对话忙时合并待交付结果；用户回来时呈现最新状态。交付完成或用户取消后停止，重启也不悄悄恢复已取消的责任。

这段过程中的持续价值，是替用户承担关注、判断和跟进成本，并随着反馈改善下一次行为。持续运行只是实现条件；持续输出消息、不断增加记忆文件，都不是价值本身。

### 适合先做什么，怎样知道它真的有用

建议先围绕已有会话、委派任务和产物完成一个小闭环：**明确责任 → 消费任务结果或材料变化 → 判断是否值得跟进 → 在原对话交付 → 接收纠正或结束责任**。外部邮箱与日历连接可以随后验证；不用等接入大量服务才检查价值，也不用先造通用事件平台。

该闭环应分别检查行为可靠性与用户收益：

| 需要证明的结果 | 有辨识力的验证方式 |
|---|---|
| 相同事件只推进一次；暂停确实生效 | 重复投递同一事件，及排队后暂停，再读取责任状态、运行和消息 |
| “无变化”有读取依据 | 制造一个来源失败或分页不完整的案例，确认不被归为静默成功 |
| 任务完成后用户能接住结果 | 主对话忙、执行进程重启、报告重试等条件下，核对最终消息与原始产物归属 |
| 纠正确实影响后续工作 | 用同类后续任务比较是否再次犯同一错误；同时检查临时要求没有变成永久偏好 |
| 主动服务比手动查看更有用 | 记录被采纳的建议、被用户纠正或关闭的提醒、重复提醒、提前发现的阻塞，以及用户还要催促几次 |

源码调研没有得到可比的留存率、节省工时或长期通知采纳率，因此不设想象中的收益数字。Star 用于筛选阅读对象；最终产品判断仍需要这些真实任务中的观察。

## 证据与未验证范围

六个仓库的公开元数据、提交快照、上述入口和失败路径均为 `Inspected`；引用的负向测试只审读，未执行。竞品部署、真实服务连接、模型效果、端到端恢复和费用均为 `Not run`，本调研不能为这些行为签发通过结论。技术笔记中无法追溯的一手实现与单次性能数字没有作为工程事实。

页面构建与相对链接检查只负责文档可读性，不证明竞品运行效果。实现建议需要在 Yuxi 自己的语义 Owner 和真实链路上验证，不能用竞品文档、测试名称或本报告代替验收。

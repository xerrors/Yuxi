# 会话唤醒

[启用助理](../advanced/deployment.md#可选启用-assistant)后，助理可以在任务结束、需要人工处理或 GitHub 条目发生指定变化时继续工作。要核对跟进是否生效，先看登记回执，再看触发后产生的输入和执行结果。

| 希望助理何时继续 | 如何登记 | 在哪里核对 |
| --- | --- | --- |
| 到了约定时间，或每隔一段时间 | 用普通[定时任务](./agent-runtime.md#用户定时-agent)。单次回访用 `upsert_scheduled_task` 的 `at` 和 `target="this_session"`，周期计划用 `cron_expression` 和 `timezone` | 定时任务列表中的 `job_id`、下次执行时间和最近运行 |
| 刚委派的工作结束或需要人工处理 | 委派时选择自动回报策略，默认回报所有结果 | 原委派回执中的 `input_id` 和 `report_wakeup_id` |
| 指定任务结束，或等到超时就查进度 | 用 `schedule_wakeup` 指定精确的 `input_id` 和 `timeout_seconds` | `list_wakeups` 中对应的 `wakeup_id` |
| 本人托付的公开 Issue 或 PR 满足条件 | 用 `watch_github` 指定事项、条目和条件 | `list_wakeups` 中的条件与检查结果 |

只等时间的自主回访也走定时任务。单次计划填写带时区偏移的时间。事项中用 `schedule:<计划ID>` 关联计划，用 `wakeup:<预约ID>` 关联条件预约。只写事项、日记或回复不会登记后续工作。

## 一次预约怎样形成后续输入

`schedule_wakeup` 要求被关注的输入属于本人在相同应用范围内的另一会话，超时时间至少为 60 秒。登记后立即返回，当前工作可以结束。已有有效自动回报或预约时，重复登记同一目标会返回冲突和原预约 ID。

后台进程检查 PostgreSQL 中的 `session_wakeups`。检查时如果任务已完成、失败或取消，按实际终态唤醒。否则到期按超时唤醒。两种条件共用一条预约，只接收一次后续输入。超时不会取消任务，助理执行时要重新查询进度。

条件成立时，服务在同一事务保存输入（Input）、接收回执（Receipt）和预约关联。提交后，唤醒以 `follow_up` 进入[输入队列](./agent-request-queue.md)，单独执行并保留登记时的交付约束。检查条件只读目标状态和结果标识。要核实任务正文，助理用 `get_result` 查询原输入对应的轮次（Turn），最终结果取该轮 `result_run_id` 指向的执行段（Run）。

## 委派任务怎样自动回报

助理调用 `create_session` 或 `submit_input` 时可选择以下策略。

- `all` 为默认值，回报完成、失败、取消以及需要回答或审批的人工等待。
- `exceptions` 只回报失败、取消和人工等待。
- `silent` 不登记自动回报。

委派输入、接收回执和回报安排同事务保存。原任务进入等待或结束后，服务按原输入查找回报安排。任务尚未启动就取消时也能回报。即时通知失败时，后台进程会补查。

协作树中，每个仍有效的人工等待点单独回报一次。等待结束时撤回尚未消费的相关回报，原安排继续跟踪任务终态。助理收到回报后要复查实际等待轮次和等待点，避免重复请用户处理。

自动回报不占自主预约额度。要停止后续回报，使用 `cancel_wakeup` 取消回执中的 `report_wakeup_id`。要停止原任务，在任务所在会话取消对应轮次。

## 跟进公开 GitHub 条目

本人在助理主对话明确托付后，先将 `github:owner/repo#123` 这样的引用写入未结事项的 `refs`，再用 `watch_github` 登记关闭、合并或任一终态条件。打开工作台、添加链接或[收到仓库评论](./assistant-inbox.md#哪些来信会进入队列)都不会自动登记。

[GitHub 扩展](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/triggers/github_watch.py)匿名查询公开条目，区分 Issue 关闭、PR 未合并关闭和 PR 合并。遇到限流时延后检查。[跟进服务](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/services/github.py)在事务外查询，接收前重新核对预约、本人事项和引用。事项结束、删除或移除关联时取消预约，文件暂时不可读时延后检查。

## 消息来源与用户交付

服务端把唤醒输入标为 `assistant_wakeup`，通道为 `internal`，外部标识对应预约 ID。完整轨迹保留触发原因和观察事实。内部输入不作为用户发言展示，也不增加授权。助理根据原任务范围[查阅最新工作资料](./assistant-memory.md#下次运行怎样恢复和查找)。

纯收件通知不能代替本人委派或修改定时任务。由它登记的条件预约即使连续触发多次，也沿用这项限制。用户直接交办的工作及其后续跟进可以在原授权范围内安排计划。

有结果要交付时，助理调用 `send`。委派回报与条件预约默认沿用已绑定的来信渠道。只有本人直接请求可以在登记时指定交付渠道，发送时仍要核对原绑定。普通定时任务不继承登记时的私聊地址，默认发到网页。是否已送达外部渠道要查[渠道回执](./assistant-inbox.md#接收与投递分别证明什么)。

## 重试、取消与恢复

`list_wakeups` 列出任务条件和 GitHub 跟进，优先显示未结束的安排。`pending` 表示等待条件，`submitted` 表示后续输入已接收。是否已排队、开始或结束，要核对关联的 Input 和 Turn。接收方会话归档、用户失效或目标不可访问时，预约进入 `failed` 并记录原因。

每个会话待处理的自主预约最多 20 条，滚动 24 小时内最多新建 20 条。取消不返还这 24 小时内的创建额度。同一轮内重放同一次工具调用会返回原预约，截止时间不变，不会重新启用已取消的预约。

`cancel_wakeup` 同时撤回尚未消费的唤醒输入。输入已进入执行时，只能通过对应会话停止该轮。会话暂停或协作树停止时，预约等待用户恢复。部署方关闭助理功能时停止补查并保留记录。

并发扫描会在锁内复查条件和预约状态。模型暂不可用时，接收事务回滚，预约保留待处理供下轮重试。提交后投递失败时，调度器沿用原输入恢复。外部操作仍需单独核对执行结果。

## 实现与验证入口

[唤醒服务](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/services/wakeups.py)负责助理授权、登记、触发和取消。[通用预约模型](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/models/wakeups.py)保存后续执行意图，[仓储](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/repositories/wakeups.py)查询助理候选与额度。[PostgreSQL 集成测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_session_wakeups.py)核对终态与超时竞争、取消和恢复。[委派授权测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/api/test_assistant_handoff.py)验证纯收件经过多次唤醒仍不能创建计划或派发任务。

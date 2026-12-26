# 助理工作区与分层记忆

本页面向维护个人助理的开发者。启用 [Assistant](../advanced/deployment.md#可选启用-assistant) 后，可以按这里的说明核对模型读到了哪些资料、用户改动的决定何时生效，以及一次提醒或整理实际做了什么。

## 各层分别保存什么

助理把工作笔记放在本人工作区（Workspace）的 `agents/assistant`。主会话以这个目录为项目目录。同一助理在其他项目中运行时，产物写入当次项目，工作笔记仍从固定目录读写。

| 位置 | 内容与维护者 | 何时读取 |
| --- | --- | --- |
| 固定提示词 | 平台维护的职责、授权、沟通和记录规则 | 每次构图 |
| `agents/USER.md` | 用户提供的背景资料 | 按公共上下文的长度限制读取 |
| `agents/MEMORY.md` | 用户维护的跨项目共享记忆 | 受用户 Memory 开关控制，助理按只读方式使用 |
| `agents/assistant/MEMORY.md` | 助理核验过的长期工作结论与经验 | 需要复用或更正时回读 |
| `agents/assistant/TODO.md` | 工作便笺 | 按需查阅，未结工作可整理进事项 |
| `agents/assistant/tasks/<id>.md` | 事项的当前决定、下一步、责任方和进展 | 本人明确引用时附节选，其余按需查阅 |
| `agents/assistant/memory/YYYY-MM-DD.md` | 按上海日期追加的阶段进展、决定和更正 | 按需检索 |
| PostgreSQL 中的会话记录 | 正式消息、输入（Input）、轮次（Turn）、执行段（Run）和交付记录 | 新轮次加载近期文字，完整记录按权限查询 |

网页助理入口要求启用共享 Memory。该开关不控制工作笔记的存取，笔记也不会自动同步到用户画像。助理没有 `remember_memory` 工具。普通文件访问仍由[文件系统](./sandbox.md)核对本人路径、链接和文件类型。

创建助理时，工作区服务补齐目录、笔记模板和离线脚本，保留已有文件。助理不自动加载公共或项目内的 `AGENTS.md`，也不创建专属的 `AGENTS.md` 或 `TOOLS.md`。文件中的文字只能提供参考，无法授予权限。

## 事项如何展示与跟进

「事项」读取 `tasks/` 下的 Markdown 原文。每件事保留一个稳定的文件 ID。助理新建文件时用上海日期和简短标识命名，例如 `tasks/2026-12-12-venue.md`。更改标题、截止日或责任方时沿用原文件名，引用也保留完整 ID。

文件头用 YAML 保存当前状态。所有事项都要有 `title` 和 `status`。未结事项（`todo`、`doing`、`waiting`）还要写明 `next`。结束时使用 `done` 或 `cancelled`。`owner` 表示下一步轮到助理、本人或其他人，省略时默认为 `assistant`。只有明确截止日时才填 `due`。

下面的示例中，12 月 12 日是创建日期，12 月 18 日是截止日。正文的「进展」按上海时间记录实际变化，每条可附多个来源。

```markdown
---
title: 核实培训场地
status: waiting
owner: external
next: 等场地方确认座位数
due: 2026-12-18
refs:
  - "inbox:example-mail"
---

## 进展

- 2026-12-12 09:10 | 场地方通知原教室检修，待确认替代场地。
  - 来源：inbox:example-mail
- 2026-12-12 10:05 | 已询问替代教室能否容纳 30 人。
```

从「助理选项」打开「事项」，默认能看到全部状态，包括已完成和已取消。窄栏按单列阅读，未结事项优先显示下一步。最大化侧栏后默认显示看板，空间足够时也可以切换到分列列表。点开事项可查阅进展，点「跟进」可把事项引用放入对话草稿。

「工作动态」也包含已结束事项的进展。排查错误时可从记录定位到原文与对应行。助理用 `write_file` 或 `edit_file` 保存后，中间件会回读并校验事项格式。校验失败时文件已经写入，需要按错误提示修正并回读。

在助理工作目录执行 `python3 scripts/workboard.pyz` 可列出未结事项，`list --all` 包含已结束的事项。`python3 scripts/workboard.pyz check 2026-12-12-venue` 校验上面的示例文件。脚本与网页共用文件格式，可用 `python3 scripts/workboard.pyz --version` 核对版本。若脚本没有声明版本或版本低于 3，直接查阅原文。坏文件或目录读取超限会产生诊断，列表可能不完整。

### 如何核对关联和提醒

`refs` 记录整件事的关联，进展中的「来源」指向这次判断用到的原件。工作台按本人权限解析关联。若 `refs` 包含不支持的类型，工作台只跳过该引用，保留事项及有效关联，并标明原文件行号。脚本和写后校验仍会提示修正。引用其他事项时可从对方查看反向关联。引用来信时可从[收件箱](./assistant-inbox.md)核对原件。

- `input:<thread_id>/<input_id>` 指向一次委托。查结果时核对该 Input 所属的 Turn、最终输出和实际产物。
- `schedule:<job_id>` 指向已登记的[计划任务](./agent-runtime.md#用户定时-agent)。工作台按编号查询本人可见的计划和最近一次运行。修改事项的 `due` 不会创建提醒，也不会自动改动已有计划。
- `github:owner/repo#123` 提供讨论编号和链接。打开工作台不会请求 GitHub。本人明确托付后，助理才用 `watch_github` 登记[条件跟进](./session-wakeups.md)。

只需等到某个时间时，助理用 `scheduled-tasks` 插件查询已有计划，再用 `upsert_scheduled_task` 创建或更新。单次提醒填带偏移量的 `at`，周期任务填 `cron_expression` 和 `timezone`。在助理主会话创建时，默认沿用该会话。登记成功后核对计划 ID、执行位置和下次时间。纯收件通知及由它产生的条件唤醒无权代替本人写入计划。

## 每轮模型消息怎样切换

助理中间件在图入口用可信的 `turn_id` 和检查点（checkpoint）中的活跃轮次比较。进入新 Turn 或尚无活跃标记时，中间件一次性加载本会话的近期文字，再接上完整的本批输入，替换当前工作消息。

历史窗口从最近 100 条候选文字中保留约 3000 token，按时间顺序提供本人文字和已公开的助理正文。本轮消息、内部事件、图片、附件和工具轨迹都不进入这个窗口。预算只限制历史部分。本批输入的附件按照[输入归属](./agent-request-queue.md#范围与事实)关联到各自消息。

同一 Turn 内追加引导、恢复审批或继续执行时沿用 checkpoint 中的工作上下文。换轮时中间件清除上一轮的摘要状态和动态激活的插件，保留会话产物和累计用量。正式消息、工具审计、原始文件及历史 checkpoint 仍可按各自权限核查。

单个长 Turn 内的[上下文压缩](./context-compression.md)会在生成摘要前归档原始对话和媒体。压缩不会自动写工作日记。

## 下次运行怎样恢复和查找

普通对话不会遍历事项、长期工作记忆和日记。本人当前输入中的 `task:2026-12-12-venue` 或工作台插入的事项引用，按出现顺序去重后最多加载两份原文节选。每份最多附上最近三条进展。文件缺失、不可读或格式有误时返回诊断，不用同名事项替补。

助理在同一 Run、同一个上海自然日内复用引用节选。调用文件写入或编辑工具后，下次请求模型时重新读取。用户手改文件后，助理在更正决定或准备交接前应回读最新原文。

追溯旧决定时，可以按项目、日期或会话 ID 搜索日记，再读取命中行的上下文。还可用[会话历史工具](../agents/tools-system.md#会话历史工具)核对本人原话和已公开的助理正文。历史工具单独检查会话权限，内部草稿和普通工具轨迹不会混入助理正文搜索。查不到记录时要说明已核对的范围。

### 长期更正怎样生效

复杂事项可在正文用「背景」「已确认决定」「有效约束」「待确认」「已撤销」分节保存依据。本人要求把截止日从周一改到周三时，助理先核对事项 ID 和原值。若原文已改为周五，或同名事项无法区分，就保留原文并向本人核实。确认后更新有效决定，另记一条带时间和来源的更正。

`create_session` 的 `handoff` 可交接当前请求、最多三条本人主对话历史文字、一份事项摘要、最多五个可读文件路径及验收条件。文件只传位置，执行者按自身权限读取。已经接收的交接材料保持原样。追加更正时用 `submit_input` 核对原会话和 `prior_input_id`，再按[委派回报](./session-wakeups.md)检查实际成果。

### 笔记如何保存

助理按上海日期选取 `memory/YYYY-MM-DD.md`。文件不存在时创建，已有文件先读后追加。把事实、推断和待确认事项分开，保留重要决定、下一步及来源。可反复使用的结论经核实后才写入助理自己的 `MEMORY.md`，附日记日期或成果路径。

同一文件按顺序修改并回读。普通文件操作没有跨调用事务，也不会自动去重。写入结果不明时先读回，再决定是否重试。笔记保存失败时应说明缺口，核实任务完成情况仍要查对应执行记录和产物。

## 日报与 Dreaming 建议

助理创建时不会自动写入任何计划。助理选项里提供“日报”和“Dreaming”两个前端建议，它们只展示用途并把一段完整描述填入主对话草稿，不会创建、启用或执行计划。用户确认需求、时间和频率后，才由普通计划任务接口登记实际计划。

日报建议用于核对未完成和今日到期或逾期的事项、近期重要进展、需要本人决定的问题和待跟进的承诺。Dreaming 建议用于在安静时段回顾近期对话、事项和工作记录，提炼已确认的决定、进展和待办，补充工作记忆并保留手工内容。两者都是可编辑的建议文本，不代表平台承诺固定时间、固定格式或自动发送。

已经存在的计划继续作为用户自己的普通计划展示和管理。普通计划绑定助理主会话时，沿用接收输入时的助理模型和助理固定审批，实际调用模型会消耗额度。触发时间只表示计划到期，主会话暂停、等待人工处理或队列中尚有其他工作时，执行可能延后。暂停阻止后续自动触发，已登记的执行仍可继续。

排查日报或 Dreaming 时，先查计划是否由用户明确创建、是否触发及对应 Input 的运行结果，再查 `send` 是否完成[交付登记](./assistant-inbox.md)。普通模型正文只留在内部轨迹中。没有来信渠道时，`send` 默认发到网页主对话。外发是否成功以渠道回执为准。

## 源码与验证入口

- [工作区服务](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/services/workspace.py)初始化笔记和脚本。[事项解析器](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/workboard/parser.py)与[工作区测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/unit/services/test_assistant_workspace.py)可核对文件格式、引用和读取失败。
- [助理中间件](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/runtime/middleware.py)管理换轮和引用缓存。[引用读取](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/services/work_context.py)决定加载哪些事项原文。
- [助理登记服务](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/assistant/services/profile.py)保存助理主会话。[登记测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_assistant_registration.py)核对重复创建不会附带计划。[调度测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_scheduled_agent_repository.py)核对用户按需创建计划后切换模型时实际接收的 Input 和 Run。

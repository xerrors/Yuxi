# 主/子智能体协作机制调研：现状与 OpenAI Codex 对比（初稿）

## 阅读指引（2026-12-17 补充）

本节与文末「调研之后的进展」不属于 2026-10-03 的调研记录；从「调研记录（2026-10-03 原文）」起是当时的原文，结论、证据、行号、日期与引用未改。

当时要判定的假设：子智能体应当与主智能体功能完全相同，由主智能体调用，形成一棵新的分叉树。原文判定执行底座已经高度同构，不同构的是上下文输入、交互原语和递归能力。写隔离应当保留差异，不随「完全相同」一起放开。

原文的限制：初稿，未修改任何代码，不构成决策记录；源码结论以 2026-10-03 的 develop/1.0 工作区为准；Responses API 抓取于 2026-10，beta 期 schema 可能变化；Codex CLI 的 TOML 字段、`max_threads=6`、`max_depth=1` 来自第三方文章，官方 learn 站点 404；没有做任何运行时验证。

## 调研记录（2026-10-03 原文）

> 2026-10-03 的初步调研分析，**未修改任何代码，不构成决策记录**；后续推进应走 spec-loop。

## 一、当前现状：Yuxi 主/子智能体交互全景

### 1.1 实体模型与生命周期

SubAgent 与主 Agent 共用 `agents` 表，仅以 `is_subagent` 列区分，是有独立配置与管理入口的一级智能体。子任务拥有独立的 Thread / Turn / Run / LangGraph checkpoint，经 `SubagentThread` 委派关系关联父 Run。两者共用同一状态机、ARQ 执行器、PostgreSQL checkpointer、租约与恢复机制。

### 1.2 调用通道

四个工具构成异步委派协议：`subagent_start` 校验白名单与父 Run 状态后创建委派关系、持久化 Input、投递 ARQ 并立即返回；`subagent_status`、`subagent_cancel` 管理单个子 Run；`subagent_await` 每 0.5s 轮询至终态，上限 30 分钟，超时附 `wait_timed_out`。

### 1.3 上下文传递

子 agent 只收到一条文本任务描述、父对话附件与父 Run 的 `tool_approval_mode`，不传父对话历史；模型配置自身优先，回退父 model_spec。终态 output Message 是父 agent 读取的权威结果。

### 1.4 能力差异：三处不同构

1. 子 agent 用 `SubAgentBackend`，中间件栈与 `ChatbotAgent` 约 90% 相同，没有 memory 与 subagent 中间件，多一层工具过滤。
2. `present_artifacts` 与 `install_skill` 在模型可见层和执行层都被拒绝。
3. 配置不继承：工具、知识库、MCP、模型各自独立选择。

### 1.5 递归禁止

三处硬编码，深度恒为 1：`SubAgentContext` 无 `subagents` 字段使中间件不装配；服务层拒绝 `creator_run.run_type == "subagent"`；执行器要求创建者必须是 `chat|resume`。当前只有一层扇出。

### 1.6 并行、取消与生命周期缺口

每个 tool_call 派生独立子线程并独立入队，同一子线程同时只能有一个活跃 Run；显式取消父 Turn 时沿 `created_by_run_id` BFS 级联取消在途子 Turn。缺口在父 Run 正常完成时：仍活跃的子 Run 不会被级联取消，继续消耗 worker 容量，只靠系统提示词约束模型。前端每个子 Run 独立 HTTP+SSE 流，受 `MAX_CHILD_STREAMS = 3` 限制。

### 1.7 同构性总评

完全同构：数据模型与生命周期、执行器与 checkpoint、配置模型。不同构：上下文输入、交互原语、递归能力。**执行底座已经高度同构，是既成事实；不同构的只剩递归深度、上下文传播方式和两个交互原语。**

## 二、业界参照：OpenAI 的多智能体协作

### 2.1 Responses API Multi-agent（官方文档）

来源：[Multi-agent guide（OpenAI 官方）](https://developers.openai.com/api/docs/guides/responses-multi-agent)。

- 六个协作原语：`spawn_agent`、`send_message`（排队消息，不触发新回合）、`followup_task`（追加任务并恢复回合）、`wait_agent`、`interrupt_agent`（打断但保留上下文）、`list_agents`（返回整棵树与状态）。
- 上下文隔离，`spawn_agent` 的 `fork_turns` 由模型决定继承多少回合。
- 所有 agent 共享请求的模型与工具集，允许递归 spawn，唯一硬节流是 `max_concurrent_subagents`（默认 3，含孙代）；官方警告 token 用量随 subagent 增加。

### 2.2 Codex CLI subagents（第三方资料）

来源：[Firecrawl: Codex Multi-Agent Orchestration](https://www.firecrawl.dev/blog/codex-multi-agent-orchestration)、[Digital Applied: Codex Subagents GA](https://www.digitalapplied.com/blog/codex-subagents-ga-multi-agent-autonomous-coding-guide)、[Codex CLI config 指南](https://majesticlabs.dev/blog/202607/codex-cli-configuration-guide)。参数应对照 openai/codex 仓库核实后再作为设计输入。

- 声明式定义 `.codex/agents/*.toml`，每个 agent 可有独立的模型、推理等级、沙盒策略与 MCP。
- `agents.max_threads` 默认 6，`agents.max_depth` 默认 1，文档警告提高深度会增加 token、延迟与资源消耗；默认形态与 Yuxi 现状相同，差异在于深度可配置。

## 三、差距对比

Yuxi 的实体与生命周期、模型与工具异构已不弱于参照，持久化最强；业界把上下文隔离视为收益。差距集中在递归深度、并发节流、上下文传播、父→子运行中干预、父终态收敛；写隔离在并行度提高后需重新评估。

## 四、对「完全同构分叉树」愿景的评估与可优化点

### 4.1 已经成立的部分

同表同生命周期、独立 checkpoint、独立配置、并行扇出、持久化恢复与级联取消的 BFS 遍历已构成「分叉树」的地基，剩余工作集中在放开深度与补交互原语。

### 4.2 P1（无论是否放开递归都应做）

1. **并发上限**。子 Run 与交互 Run、Durable Task 共享同一批 worker 执行槽（Durable Task 已有 PG claim 上限 4 的先例），无上限扇出会饿死交互链路。建议每父 3-6、全局预算另计，在 `SubagentRunService.start` 闭合。
2. **父终态的结构性收敛**。父 Run 终态时级联取消在途子 Run（复用既有 BFS），或显式 detach 并留下可观察记录；已有级联取消的 e2e 测试基础可扩展。

### 4.3 P2（实现分叉树愿景的核心）

3. **深度可配置，三处硬编码收敛为一处语义 Owner**。建议放在服务层，默认维持 1；委派链与 BFS 天然支持任意深度，委派方向单向，树不会成环。须同时落地并发上限与预算保护，否则深度×扇出组合爆炸；ADR `2026-09-17` 需要修订。
4. **父→子 steer**。把已有的用户→主 agent steer 机制沿委派关系延伸，运行中修正方向不必取消重来。
5. **树级观测**。`subagent_status` 升级为返回子树快照；`MAX_CHILD_STREAMS=3` 的连接预算需重新设计。

### 4.4 P3（对齐业界但可延后）

6. **`subagent_await` 等待语义**。轮询期间父 Run 占着 worker 槽位没有进展；可评估复用 interrupt/resume 释放槽位（父 Run 分段）或事件驱动轮询，深树还需要 wait-any。触及 Run 分段语义，需单独决策。
7. **结构化上下文包**。`subagent_start` 可选附带父对话摘要与相关文件/类型清单，由模型显式构造，不自动继承历史。
8. **`present_artifacts` 禁用重审**。子 Run 展示自己的 artifact 可能自洽；`install_skill` 涉及共享可变状态，建议维持禁用。

### 4.5 愿景需要修正的部分

「完全相同的功能」里写隔离应保留差异。Yuxi 父子共享 Project Workdir，靠执行边界约定：默认模式子 agent 不直接写 Project，结果交回主 agent（archived ADR 2026-09-08）。树更深、并行更高时冲突放大，届时要么引入运行级写域，要么把「结果交回」升级为工具层强制。

### 4.6 风险清单

token 随子 agent 数量与深度放大，深度增加墙钟延迟；无上限扇出会饿死交互链路；三处递归禁止点与提示词级生命周期约束是维护陷阱；深树 × 并行流超出前端连接预算，需先有树级聚合再放深度。

## 五、证据可信度与未验证范围

- 源码结论：探索代理全量调研，本文抽查关键主张（递归禁止、禁用工具双层边界、中间件栈对比），两者一致；前端投影细节来自探索代理报告，未逐行抽查。
- Responses API：官方文档，2026-10 抓取，beta 期 schema 可能变化。
- Codex CLI 参数：第三方文章，官方 learn 站点 404；作为设计输入前应对照 openai/codex 仓库 `docs/config.md` 核实。
- 未做任何运行时验证（未起 Compose、未跑 e2e）；本报告不改变任何现有行为的结论。

## 调研之后的进展（2026-12-17 补充）

原文引用的 SubAgent 实现已不在工作区（分支 main，HEAD `9eb99ad5`）；`backend/yuxi` 与 `frontend/src` 中检索不到 `is_subagent`、`SubAgentBackend`、`subagent_start`，`file:line` 不能按当前工作区复现。需要当前行为时以[统一 Session 协作模型](../decisions/implemented/2026-10-03-session-cooperation.md)与[会话协作](../../agents/session-cooperation.md)为准，本文只作背景。

同一日期的统一 Session 协作决定（implemented，并被后续决定补充）移除了 SubAgent 专用身份、后端、目录和白名单入口。下表默认值、范围与工具名按工作区源码核对，其余以该决定与指南为准。

| 原文建议 | 当前处理 |
| --- | --- |
| 4.2-1 并发上限 | 整树共用执行名额：`max_cooperation_concurrency` 默认 12，接受 1 到 20，树级锁内领取 |
| 4.2-2 父终态收敛 | 父 Turn 正常结束或失败不终止子 Turn；完成通知持久保存，默认不唤醒已结束的父任务；显式「停止全部」才沿协作树取消 |
| 4.3-3 深度可配置 | `max_cooperation_depth` 默认 1，显式保存的 0 禁止新增子会话 |
| 4.3-4 父→子 steer | `send_message` 与 `cancel_turn` 覆盖，目标是同用户同 APP 的任意活跃会话，可跨兄弟与层级 |
| 4.3-5 树级观测 | `list_sessions` 与状态面板、协作列表 |
| 4.4-6 等待语义 | 等待持久记录唤醒条件与超时并释放 worker 执行槽；`wait` 无参时任一任务结束即返回 |
| 4.4-7 上下文包 | 非目标：新会话只接收显式描述，不复制父历史、checkpoint 或附件 |
| 4.4-8 禁用工具重审 | 专用工具与白名单随 SubAgent 身份移除；产物归属产生它的 Session/Turn/Run |
| 4.5 写隔离 | 同树共享派发方的沙盒与 Project Workdir，并行写入由任务分工协调；第一版不引入 worktree 隔离 |

仍可沿用：4.5 的共享目录并行写冲突是已接受的边界，尚未解决；4.6 的成本、容量与观测风险在树级名额和等待释放之后仍然成立；Codex CLI 参数作为设计输入前仍需对照 openai/codex 仓库的固定提交核实。

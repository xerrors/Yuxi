# 上下文压缩机制

Yuxi 只用一个压力阈值控制自动压缩。请求达到阈值后先确定性压缩大工具结果，重新计量后仍达到同一阈值，才调用摘要模型。配置入口见[智能体配置](../agents/agents-config.md)，中间件顺序见[中间件](../agents/middleware.md)。

## 模型每一轮看到什么

压缩不删除 PostgreSQL 里的聊天消息。完整原文先写入当前 Workdir，再决定模型看到多少。

- 工具结果产生时，超过固定阈值的非文件工具结果换成截断预览和文件引用，这层替换同时写进 checkpoint。
- 请求达到压力阈值时，超过 `summary_tool_result_token_limit` 的工具结果换成首中尾预览。
- 压缩后仍达到阈值时，较早历史换成一条摘要消息。

后两层只改写发给模型的那份消息视图，不写回 checkpoint。全文在 `outputs/large_tool_results/`，摘要历史在 `outputs/conversation_history/session_<id>.md`。模型自己用 `read_file` 读路径取回全文，压缩不会自动补回。

同一轮压缩还会裁剪 `write_file` 和 `edit_file` 的 `content`、`old_string`、`new_string`，模型只能再读文件取回全文。`file_path` 不裁剪。

压力判断和预览长度都是近似值，不作计费口径。完整结果写不进 Workdir 时，压缩抛错并让本次模型调用失败，不会用裁剪内容顶替原 ToolMessage。

摘要成功后，模型先看到摘要消息，随后是 cutoff 之后的原文消息。摘要保存在 checkpoint 的 `_summarization_event` 里，后续请求按它跳过已摘要区间。system prompt 和 tool schemas 每次运行按当前 Agent 配置重新装配。

摘要是 HumanMessage。摘要创建时已经存在的 AI 消息会丢掉绑定在旧上下文的推理块，之后新产生的推理保留。

同一线程后续压缩追加同一个历史文件，上一轮的摘要消息不重复写入。文件供人阅读，不保证无损还原工具调用 ID、artifact 或 provider 元数据。

摘要模型就是当前会话的主模型，直接调用，不经过主模型的重试中间件和用量统计，调用带 `TAG_NOSTREAM`，不会流给用户。它看到的历史是 XML 序列化的压缩视图，图片换成归档路径。历史超出输入预算时只看到首尾两段，中间部分丢弃。

## 什么时候触发

自动压缩在每次主模型调用前执行，主动压缩用 `aforce_summarize`，两者在实际摘要请求前都刷新当前调用者的授权。

入口低于阈值时直接调用主模型，成功后不发压缩事件。计量口径是有效消息、system prompt 和 tool schemas 的近似 token 总和，调大工具集或系统提示会更快触发压缩。主模型返回 `ContextOverflowError` 时，系统从确定性压缩开始走完整流程。

cutoff 由 `summary_keep_messages` 决定，保留最近这么多条消息，并避免把一对 AI 消息和它的 Tool 消息切开。cutoff 为 0 时不生成摘要，用压缩视图再调用一次主模型；仍被拒绝时错误原样上抛，本次模型调用失败。

主模型已报超限并进入摘要后，保留的尾部工具结果还会再收一轮，替换只用于本次请求。

摘要请求按模型 profile 的 `max_input_tokens` 预留输出，并保守估算模板和历史，模板本身超出预算时调用前就失败。模型窗口未知时改用 2,048 token 输入预算和 1,024 token 输出上限并记录警告。估算不是供应商的精确 token 计数，仍要用目标模型验证。

## 主动压缩

主智能体的状态面板提供「压缩上下文」按钮，只对主线程开放。它发起一次同步维护请求，用会话冻结的配置快照准备 Context，不经过 AgentRun、Input 队列和 SSE 压缩事件。

从检查空闲到更新 checkpoint，服务全程持有 Session 行锁。线程里有 `running`、`waiting`、`cancelling` 的 Turn 或 `pending` 的 Input 时返回 `409`，`detail.code` 是 `thread_busy`，等这一轮结束后再点。普通输入接入用同一把锁。

历史不够长时返回 `status: no_op`，checkpoint 不变。成功时返回 `status: completed`、压缩前后的近似 token、压缩掉的消息数和历史文件路径，checkpoint 追加摘要 event，PostgreSQL 消息不变。`before_tokens` 和 `after_tokens` 只统计消息，不能直接和阈值比较。

## 事件和状态提示

自动压缩发三个 custom event，映射成公开 SSE 的 `yuxi.session.turn.context_compression`，状态在 `compression.status`。`started` 在确定性压缩前发出，`completed` 在压缩后的主模型调用成功时发出，`failed` 在出现未处理异常或取消时发出。SSE 只负责实时提示，可恢复的摘要状态读 PostgreSQL checkpoint，历史内容读 Workdir 文件。

状态面板用下一轮模型输入的近似 token 除以 `summary_trigger_tokens` 计算压力，后者由 `summary_threshold` 乘 1024 得到；它为空时退回模型上下文窗口。比例达到 85% 时显示手动压缩建议，这个比例只影响提示。

## 配置

压缩相关字段只有管理员和超级管理员能改，权限与默认值由[智能体配置](../agents/agents-config.md)说明。

`summary_prompt` 有两个坑。模板缺少 `{messages}` 时格式化不报错，摘要请求里没有历史，压缩照常写入 checkpoint，模型从此看不到旧对话。模板里出现其他花括号占位符时，摘要请求在调用前抛 `KeyError`，本次模型调用失败。

## 文件、权限和用量

摘要历史和长工具结果写入当前 Session 的 Project Workdir 的 `outputs/` 目录，能访问这个 Workdir 的会话和协作子 Agent 都能读到。文件可能包含完整工具返回和用户对话，应按用户数据保护，写入过程不做脱敏或加密。路径校验和可见范围见[沙盒与文件系统](./sandbox.md)。

文件中间件转存长结果时，Deep Agents 在 `outputs/large_tool_results/` 下按正文的 SHA-256 摘要分目录保存文件。模型超出上下文限制后，末尾工具结果的转存也沿用这一规则。即使不同轮次或协作成员复用同一个工具调用 ID，内容不同的回执也各自保留。回看时使用预览里的完整路径。

摘要触发使用近似 token 统计，内部摘要模型调用不进入用量统计，状态面板的数据不能当作完整账单。供应商口径见[中间件](../agents/middleware.md#token-用量)。

## 失败和恢复

`started` 之后没有 `completed` 时，读同一 Run 的 error 事件和 `compression.error`。

确定性压缩写不进 Workdir 时抛错，本次模型调用失败，state 里的 ToolMessage 不变，修好 Workdir 后重新发起这一轮。工具结果卸载写不进时，结果原样进入 state 和模型视图，本次调用继续。

摘要历史或对话媒体写不进 Workdir 时抛错，checkpoint 里的旧摘要 event 不变。摘要模型返回空内容时同样不写新 event。

摘要后模型找不到旧内容时，让它 `read_file` 读摘要消息里的历史文件路径。文件缺失时完整原文仍在 PostgreSQL 消息里，系统不会自动回填。

前端出现摘要文本，说明把内部摘要流当成了 messages 事件，检查事件映射。

摘要请求被服务端以同类上下文超长错误拒绝时，下一次发送的历史预算降为上一次的 80%，最多再重试 5 次。每次发送前重新核对当前调用者的权限，固定指令、输出预留和完整历史归档都不变。历史已无法在预算内形成有效输入，或第 6 次请求仍超长时，系统保留服务端的上下文超长错误并失败。权限、网络、取消和其他模型错误不触发这条缩减重试。

自动压缩先保存历史文件，再调用摘要模型，两者都成功后才构造新的 `_summarization_event`。任一步失败都会中止当前模型调用，已有的摘要事件保持不变，错误文本不会写进摘要视图。主动压缩的失败边界相同。

摘要已归档但最后一次主模型调用失败时，checkpoint 没有摘要事件，这次归档的历史文件也没有被引用。下一次压缩会生成新的历史文件，旧文件留在 `outputs/conversation_history/` 里。不要从相邻 Run 的摘要文件或消息推断当前 Run 的结果。

# 工具系统

工具来自注册表内置工具、插件专属工具、MCP server（含内置 `knowledge` MCP）和中间件工具。Graph 创建时准备可执行工具，模型可见范围由运行时按用户权限、Agent 配置和插件激活状态决定。

## 注册一个内置工具

普通内置工具使用 `@tool` 注册：

```python
from yuxi.modules.extensions.tools.registry import tool


@tool(category="builtin", tags=["示例"], display_name="示例工具")
def example_tool(text: str) -> str:
    """返回处理后的文本。"""
    return text
```

实例须带 `name` 和 `category="builtin"`；只有 `builtin` 进入运行装配和 Agent 工具选项。

已构造的实例不走装饰器：从 `yuxi.modules.extensions.tools.registry` 导入 `ToolExtraMetadata` 和 `register_tool`，调用 `register_tool(tool, ToolExtraMetadata(...))`。

注册表不自动发现，登记语句须放在启动时会导入的模块里。

验证：进程内 `get_tool_metadata(category="builtin")` 出现该工具名，或登录后请求 `GET /api/system/tools?category=builtin` 读到同一条目。

工具的注册不等于授权。产生文件、网络或数据库副作用的工具必须在执行边界再次校验当前用户和目标资源。名称也要唯一：插件专属工具与已注册内置工具或平台中间件工具同名时，部署边界直接拒绝；同一 Graph 里本地工具与中间件、插件工具同名会在构图时失败。

## 会话历史工具

平台给每个正常运行的智能体提供这两个工具；关闭长期记忆、未选择协作插件时仍能引用对话。执行时核实当前 Run 和 Worker 租约，读取范围限定在会话所属的用户和 APP 内；缺少运行身份或租约失效时返回 `status=error`，不抛异常。

- `search_thread_messages(query)`：默认 5 条匹配摘要，最多 10 条，只搜索活跃会话正文。
- `read_thread_messages(thread_id)`：默认返回最近一条用户消息或未调用工具的助手消息，`limit` 为 1–20。
- 读取多条消息时，内容超限会优先保留指定的 `message_id` 及其附近的消息。未指定时优先保留最近的消息。结果仍按时间从早到晚排列，发生截断时返回 `truncated=true`。

`message_id` 定位搜索命中所在窗口，`include_tools=true` 才带工具调用和结果。

普通读取限活跃会话。传 `turn_id` 或 `input_id`（二选一）可定位指定任务，包括已归档会话中的任务；默认返回该轮最终答复与任务状态，尚无答复时消息列表为空。

超出字节预算的消息、工具调用和整体响应会截断并标记 `truncated`，详见[会话协作](./session-cooperation.md#工具与用户操作)。

## 内置工具：向用户提问

`ask_user_question` 的 `questions` 参数是包含 1-5 个问题的列表，每项必须提供非空 `question`。纯问答省略 `options`；选择题的 `options` 是最多 5 项的对象列表，每项提供非空 `label` 和 `value`，可附带 `description`。`multi_select` 和 `allow_other` 使用 JSON 布尔值，分别默认 `false` 和 `true`。`operation` 是可选的操作说明。

工具入口校验参数，去掉文本首尾空白并补齐默认字段；省略 `question_id` 时按问题位置生成 `q-1` 等稳定 ID。整组问题的 ID 必须唯一，显式 ID 与生成 ID 冲突同样会被拒绝。JSON 字符串、包装对象、字段别名、字符串选项和字符串布尔值都会报工具参数错误，不创建等待点。

工具返回 `questions` 和 `answer`。`answer` 是恢复时交给 `interrupt()` 的回答映射，以 `question_id` 为键，值可能是字符串、列表或对象，工具本身不校验也不补齐；平台恢复入口和 Web 客户端都要求每个问题都有答案。

LangGraph checkpoint 保存标准问题结构，执行服务将其投影为持久等待点，投影不重新生成 ID；恢复沿用同一 Turn，并创建下一段 Run。回答必须覆盖等待点全部问题并保持顺序，否则请求被拒绝，Turn 保持等待；等待点已被消费或已经变化时拒绝恢复；同一 Idempotency-Key 重放返回首次回执，改动回答内容会冲突；同一轮并行产生多个等待点时，只有全部是协作等待才能聚合恢复，否则显式失败。

Web 和 Public API 客户端使用等待点中的 `question_id` 提交回答，Web 不重新生成 ID；npm CLI 遇到等待点只提示转到网页继续。协议入口和错误码见 [Public API](../advanced/agents-public-api.md)。

部署升级前如果要收窄工具参数 schema，先停止接收新的提问，完成或取消已有的提问等待点，再替换 API 和 worker。LangGraph 恢复会重放 checkpoint 里的原始工具调用参数；旧入口接受的字符串选项等参数会被新 schema 拒绝，即使等待点的问题已经标准化，也不能直接恢复。升级不会自动迁移或取消这些调用。

## 内置工具：记录改进线索

`mark_for_improvement(reason)` 与 `ask_user_question` 同属基础内置工具，所有正常 Agent 图自动注册，不受工具选择、模型、专属 Skill 或插件激活状态限制。基础工具集合还包含两个会话历史工具，注册、授权和门控共用同一集合。

`reason` 去除首尾空白后为 1–4000 字符，写明实际问题或经验、相关步骤或错误、已尝试的处理和当前结果，区分事实与推测，不含凭据和无关原始用户内容。同一问题不重复记录，普通完成任务不要求标记。记录后继续处理原任务；工具自身失败时不循环调用，也不声称已保存。

没有真实 Run 或工具调用 ID 时，工具拒绝保存。executor 在 PostgreSQL 事务中锁定 Run 行，再次检查账号、Agent 使用权和有效执行租约。提交后返回 `{id, run_id, saved:true}`；同一 Run 的同一次调用重放返回同一 ID，改动原因会冲突。数据库失败或原因无效时返回工具错误，授权被撤销仍会终止执行。

标记保存为待复盘线索，Run 后续失败或取消不会删除已提交标记。它不表示经验已验证或 Skill 已更新，也不修改 Skill 或同步 Langfuse。权限、保留和分页见[反馈采集](../advanced/agent-feedback.md#反馈采集)。

## 知识库工具

知识库工具由 `knowledge-base` 插件声明的 `knowledge` MCP server（默认启用）提供。Agent 启用该插件并用 `load_plugin` 激活后，运行装配从 server 的真实目录加载 `list_kbs`、`query_kb`、`find_kb_document`、`open_kb_document`、`search_file`；名称、参数 Schema 和结构化结果取自 Knowledge MCP 的目录与响应。

`query_kb` 的 `kb_id` 可传单个 ID 或非空数组，数组返回 `kb_ids` 和按库顺序合并的结果，任一库不可见或失败则整次失败。

每次出站调用自动附带代表当前用户和会话选择的短期委托，不需要在 Agent 的 MCP 字段添加本平台 Knowledge 或个人 OAuth 连接；缺少可信运行上下文时连接不装配。内置连接器的连接配置由代码管理，管理页不能配置共享凭据，接口不能修改或删除。单次调用限时 120 秒，失败时只返回参数、资源和重试方向的固定指引。

每次工具调用都重新解析当前用户读取权限与会话选择的交集，模型提示词和 Agent 配置都不能授予权限。关闭 Knowledge 时保留内置 server 身份，能力发现和执行按不可用处理，`load_plugin` 返回不可用且不记录成功激活。这五个名称属于 MCP，Skill 不声明运行依赖。边界见[知识库机制详解](../mechanisms/knowledge-base.md#agent-如何看到知识库)。

## 内置工具：网页搜索

`web_search` 支持 Tavily、DeepSeek 和豆包 Custom，返回标题、URL、短摘要、相关片段和可选正文。`web_fetch` 支持 Tavily Extract 和 DeepSeek Fetch，读取指定 HTTP(S) 网页的 Markdown 正文；豆包不支持抓取，搜索摘要不能当作任意 URL 的抓取结果。分数保留供应商原始量程和 `score_max`（Tavily 与豆包为 1，DeepSeek 为 3），跨供应商比较前先核对含义。

搜索词上限按供应商区分：Tavily 400 字符、豆包 100 字符、DeepSeek 128 字符，DeepSeek 的站点与时间过滤拼进查询词后一起计入；超限返回工具错误，不做静默截断。`count` 为 1–50，Tavily 最多 20 条；DeepSeek 的正文只支持 markdown。

超级管理员在“设置 → 网络搜索”选择搜索和抓取服务，并编辑各供应商的 API Key；测试可用未保存的草稿，只影响该次测试。优先级和生效时机见[网络搜索配置](../advanced/configuration.md#网络搜索与网页正文)。凭据由服务端配置持有，不进入 Agent Context、Skill 或沙盒用户环境，错误信息不含凭据和供应商响应正文。

两个工具的注册名随代码稳定存在。每次构图时装配器读取有效供应商和凭据，只把已配置能力加入本轮 ToolNode；未配置的能力记录 `component=web_search` 或 `component=web_fetch`、原因和 `available=false`，本轮不绑定。每次调用重新读取有效配置，页面保存可影响已绑定工具的后续调用。缺少凭据或调用失败时返回工具错误，不跨供应商重试；搜索无命中返回成功的空列表，抓取没有可用正文时明确失败。目录里出现工具名只证明已注册，本轮是否可用看实际对话中的工具 schema 和结果。

## 工具组装流程

内置 Agent 创建 Graph 时执行：

1. `prepare_agent_runtime_context` 按当前用户权限解析工具、知识库、MCP、Skill 与插件配套内容；工具默认取当前用户可用的全部内置工具，显式选择里已不可用的条目不再保留，并标记能力受限。
2. `resolve_configured_runtime_tools(context)` 注册直接选择的通用工具，加入基础工具集合，加载直接选择的 MCP 工具；配置里未注册的名称记录告警并跳过。
3. `PluginLoaderMiddleware` 提供插件摘要和 `load_plugin`；加载成功返回入口正文并保存 `activated_plugins`，从下一轮模型请求开放插件能力。
4. `RuntimeAuthorizationMiddleware` 在模型请求前复查身份、刷新资源并过滤模型可见工具，在工具调用前按当前授权和来源再次拒绝；工具执行器复核具体文件、知识库、MCP 和用户身份。

模型目录里的工具名必须唯一，冲突在装配阶段失败：同一 Graph 内本地、中间件与插件工具重名时构图失败；MCP 工具名与本地、中间件、插件或另一个连接器的工具重名时，该连接器整批不发布并记录不可用原因，插件激活要求整批成功。外部 MCP 工具名是 `mcp__{slug}__{原始名}`，标识超长或含特殊字符时改用 `mcp___<摘要>`，并在描述前补上来源。

# 运行图的工具身份与 checkpoint 拓扑

## 简介

业务 Run 身份占用了 LangGraph 图流重连用的 metadata.run_id，清理 checkpoint 时简化协作节点会让同一份 checkpoint 在两个拓扑间恢复。当时只在交给 LangGraph 的副本里改名为 yuxi_run_id，清理图保留协作节点和状态通道，结果查询只读必要列。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/agents/runtime/agent_backends/chatbot/graph.py

## 问题

三处边界要同时守住。

- **身份。** 业务 Run 身份不能占用 LangGraph 为图流重连保留的 `metadata.run_id`。
- **拓扑。** 运行图和 checkpoint 清理图必须共享协作节点和状态通道。清理图简化协作节点时，同一份 checkpoint 会在两个不同拓扑间恢复。
- **查询。** 精确协作结果查询要保留 Turn/Run 归属，同时避免读取无关的大载荷。

## 决策

### 实现方案

BaseAgent 只在交给 LangGraph 的 metadata 副本中把业务 run_id 移为 yuxi_run_id，追踪与数据库保持原业务身份。Chatbot 继续沿用现有构图函数。工具来源及重名处理由[外部 MCP 工具的模型名称](./2026-12-01-mcp-tool-namespace.md)接替。

checkpoint_only 继续禁止模型、资源发现和实际工具执行，同时保留只声明节点与工具的协作中间件，使状态 API 看到原始节点和通道。协作精确结果查询只选择读取结果所需的 Input、Run 和 Message 字段，保留 Session、Turn 归属及 result_run_id 校验。现行读取入口见[会话协作插件决定](./2026-12-11-session-cooperation-plugin.md)。

## 替代方案

- 全量提取通用构图框架：当前普通 Chatbot 修复没有第二个消费者，不承担该维护表面。
- 清理时简化协作节点：会让同一 checkpoint 在两个不同拓扑间恢复。
- 保留结果查询的整行读取：功能正确，但额外读取 Input 正文、配置和 Run 输入载荷；采用最小列投影后以实际 SQL 证明边界。

## 后果

LangGraph checkpoint 保存 yuxi_run_id 和 turn_id，追踪与数据库继续使用原业务 Run ID。checkpoint_only 保留协作节点声明，状态 API 不执行模型或工具，也不读取运行资源。

协作结果以精确 Turn.result_run_id 指向的 Run 和输出 Message 为准。列投影服务精确结果读取。实际 SQL 验证选择列表只含所需列，证据范围限于读取字段。

## 验证

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| checkpoint 持久业务 ID 且继续不重放输入 | metadata 保留键冲突 | BaseAgent | `test_chat_service_langfuse_stream.py` 的真实图三安全边界；`test_steer_aggregates_and_yields_into_same_turn` 的真实 worker | 含原业务 run_id 的图继续执行，输入和工具不重放 | Passed |
| 持久 checkpoint 绑定精确业务结果 | metadata 或结果身份串用 | BaseAgent、checkpoint storage | `test_worker_preserves_selection_and_completes_after_knowledge_error` 后独立 AsyncPostgresSaver 回读 | yuxi_run_id 等于精确 Turn.result_run_id，turn_id 匹配，完成状态和持久输出 Message 归属一致 | Passed |
| 清理图保留协作节点和状态 | 取消 checkpoint 丢拓扑 | Chatbot graph | 真实图 nodes/channels 与取消 checkpoint 回读；`test_sessions_use_public_state_and_shared_sandbox[False-False-True]` 真实 worker 取消链 | 去掉清理图协作中间件时拓扑断言失败；清理构图读取资源时失败 | Passed |
| 精确结果不读取无关大载荷 | 结果查询额外列 | cooperation repository/service | `test_session_cooperation.py::test_exact_result_survives_next_turn_and_queued_input_keeps_identity` 的 PostgreSQL get_result 与实际 SQL | Input messages/input_payload 和 Run input_payload 不被选择，A 完成且 B 派发后仍返回 A | Passed |
| Knowledge 关闭拓扑中的 checkpoint 消费者 | 部署装配差异 | Knowledge bootstrap、BaseAgent | `test_worker_preserves_selection_and_completes_after_knowledge_error` 的 disabled 分支 | 未切换到关闭 Knowledge 的独立拓扑 | Not run |

metadata、协作拓扑与查询列的目标缺陷均验证恢复时失败、修复后通过。真实 worker 证据来自启用 Knowledge 的部署，错误处理链的 checkpoint、数据库状态、输出归属及 Session/Run 知识选择经过独立回读；它不证明 Knowledge 关闭拓扑。

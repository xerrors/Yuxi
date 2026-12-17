# Agents API 维护索引

字段、事件、错误码和兼容边界以 [Public API 参考](../advanced/agents-public-api.md) 为准。

## 契约与实现

| 维护内容 | 契约 |
| --- | --- |
| Session、Turn、Items、HTTP 与 SSE | [Public API 参考](../advanced/agents-public-api.md) |
| Input 接收、FIFO、steer、等待与取消 | [Agent 输入队列与调度](../mechanisms/agent-request-queue.md) |
| 配置快照、执行归属与最终结果 | [Agent 运行时上下文](../mechanisms/agent-runtime.md) |
| 附件与草稿文件 | [文档处理](../advanced/document-processing.md) |
| API Key 与可见性 | [API Key 接入](../advanced/api-key-integration.md)、[资源权限](../mechanisms/resource-permissions.md) |
| Web、CLI 与 Demo 消费 | [命令行工具](../intro/cli.md) |

实现入口：`backend/yuxi/api/routers/public_v1/agents`、`backend/yuxi/modules/agents/`。

三端读写都走 `/api/v1/agents/sessions`。建会话有两个入口，必须一起改：CLI 与 Demo 用公开的 `POST /api/v1/agents/sessions`，可只建空会话或同时接收首批输入；Web 用内部路由 `POST /api/agent/threads`，只建空对话且不进 OpenAPI，两者都返回同一份 `SessionResponse`。

## 改完怎样确认

协议或公开状态变化，核对 Web、CLI、Demo 和运行实例的 `/openapi.json`；接收、队列、附件或恢复变化，用真实 PostgreSQL、HTTP、worker/SSE 和最终持久结果验证，证据层级按[测试规范](./testing-guidelines.md)选。

执行结果只认目标 Turn 的 `result_run_id`，模型正文结束、Run `interrupted` 或 `yielded` 都不算完成。响应丢失时用原幂等键查回执并回读持久资源，不要重发提交；回执 `404` 只说明这次查询没找到记录，原请求可能仍在途。

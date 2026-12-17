# 接入 Langfuse

Langfuse 把一轮 Turn 的模型调用、工具调用、耗时和错误放进同一条 Trace。它是可选观测服务：未配置、初始化失败或暂时不可用时，聊天和 AgentRun 照常运行，业务结果以 PostgreSQL 记录为准。

## 一次调用能看到什么

`uid` 映射 Trace `user_id`，`thread_id` 映射 `session_id`，`turn_id` 映射根观察 `agent.turn`，`run_id` 映射观察 `agent.run`，后者记录该执行段的模型、工具、耗时和错误。`agent_id`、`operation`、`message_type` 进 metadata 与 tags；用户名、登录用户 ID、部门 ID 也在 metadata 里，属于个人信息。

同一 Turn 的所有 Run 共用一条 Trace：Trace ID 由 `turn_id` 派生，首个执行段把 Trace ID 和根观察 ID 写进 PostgreSQL，恢复段沿用。根观察在 Turn 到达 `completed`、`failed` 或 `cancelled` 后才导出；停在等待点的 Turn 只有 `agent.run`，等待与恢复的间隔计入整轮耗时。`failed` 和 `abandoned` 的观察记为错误级别。

## 哪些数据不在这里

费用不在这里：Yuxi 不写费用字段，控制台是否显示费用由 Langfuse 决定，不能当账单，用量见[按用户统计模型用量](./model-usage-tracking.md)。未配置或导出失败时没有 Trace 也不补写，失败只记警告：根观察导出限时 2 秒且不重试，Run 结束后的刷新与 Trace 地址解析分别最多等 2 秒和 5 秒；刚结束的数据可能因客户端缓冲短暂落后。

## 配置

在 API 和 worker 的运行环境中设置：

```dotenv
LANGFUSE_PUBLIC_KEY=<your-public-key>
LANGFUSE_SECRET_KEY=<your-secret-key>
LANGFUSE_BASE_URL=https://cloud.langfuse.com
```

公钥和密钥都非空且 `langfuse`、`langfuse.langchain` 能导入，tracing 才启用，镜像已带 `langfuse>=4.0.0`。`LANGFUSE_ENABLED` 不填默认开启，取 `0`、`false`、`no`、`off` 时关闭。自托管或区域实例必须填 `LANGFUSE_BASE_URL`，它也是 Trace 跳转的同源基准，用 Langfuse Cloud 可留空；只设已弃用的 `LANGFUSE_HOST` 时导出发往该地址，基准仍是 `https://cloud.langfuse.com`，跳转被判不同源。

客户端按进程缓存，修改环境变量后重新创建 API 和 worker；改过依赖时还要重新构建镜像：

```bash
docker compose up -d --force-recreate api worker
```

密钥只放在受保护的运行环境中，不要写入仓库、Agent 环境或公开日志。

## 谁可以打开 Trace

会话调试面板（超级管理员并打开调试模式）用 `GET /api/agent/threads/{thread_id}/turns/{turn_id}/langfuse`，只能读自己的会话；Dashboard 反馈详情用 `GET /api/system/agent-feedback/{feedback_id}/langfuse`，可复盘其他用户的反馈；[Agents Public API](./agents-public-api.md) 的 Run 资源 `GET /api/v1/agents/sessions/{session_id}/runs/{run_id}` 按会话归属返回 `langfuse_trace_id` 和 `langfuse_url`。

超级管理员在左侧导航底部头像菜单打开「调试面板（非生产环境）」，再打开面板顶部的「对话 Debug」开关，会话右侧出现「调试」分区，Trace 跳转在分区里按 Turn 发起。开关状态只存在当前浏览器，关掉开关或不再是超级管理员时该分区不再显示。

前两个接口只接受超级管理员的产品 JWT，普通用户、普通管理员和所有 API Key 都被拒绝；原会话、文件与操作权限仍由各自接口校验。反馈规则见[智能体反馈](./agent-feedback.md)；能否打开对应的 Langfuse 项目由 Langfuse 判断。

Trace 关联在进入模型流前固化并提交，失败、取消或中断的 Run 也能跳转，跳转只读本轮关联。

## 验证是否生效

重新创建 API 和 worker 并确认 `/api/system/ready` 已恢复；用测试账号发起一次真实对话，在 Langfuse 控制台按 `session_id`、`agent_id` 或时间找到 Trace，核对根观察 `agent.turn`、Run 观察、模型与工具调用和耗时；对助手消息提交测试反馈，在 Dashboard 反馈详情里打开本轮 Trace。

## 常见问题

**看不到 Trace**：确认 API 和 worker 都读到公钥与密钥、`LANGFUSE_ENABLED` 未关闭、`LANGFUSE_BASE_URL` 可访问；本轮没有 Run 固化 Trace ID 时提示「本轮暂无可用的 Langfuse Trace」。**提示「Langfuse 当前不可用，请检查配置或稍后重试」**：地址解析失败或与基准不同源。**反馈无法打开 Trace**：会话已删除时接口返回 `404`，页面提示「反馈已不可用，请刷新列表」，否则确认账号能访问对应 Langfuse 项目。

# Web 反馈接口

只接受产品 JWT：有效 API Key 返回 403，无效、已撤销、已过期或不带凭据返回 401；Public API 下同名路径未注册路由，返回 404。

## 反馈采集

仅自己的终态 Turn 可评价：`run_id` 等于该 Turn 的 `yuxi.result_run_id` 且该 Run 有非空最终输出；等待中、中间 Run 或无最终回答返回 409，目标不存在或属于其他用户、其他 APP 返回 404。

会话接口前缀 `/api/agent/threads/{thread_id}`。`PUT /turns/{turn_id}/feedback` 提交完整当前值 `{run_id, rating, reason}`，多余字段被拒；`rating` 为 `like` 或 `dislike`，`reason` 可省略或 `null`、最多 2000 字符，非法取值返回 422，成功返回记录 ID 和持久值。

每个 Run 只保留一份当前用户评价，重复提交相同值不新增行，新值覆盖旧值，不保留点击历史。

`DELETE /turns/{turn_id}/feedback?run_id=…` 撤销当前用户评价，校验同 PUT，重复撤销返回 204。

`GET /feedback` 读自身会话：`source` 为 `user` 或 `agent`，`run_ids` 重复参数最多 100 个，`limit` 1–100（默认 50），`after` 用上一页 `last_id`，游标不属于同一身份或过滤条件返回 400；返回 `{items, has_more, last_id}`。会话归档后仍可查询，会话删除后不再返回，硬删除 Run 级联删除。

`GET /api/system/agent-feedback` 仅 `superadmin` JWT，可按智能体、来源、评价筛选，`limit` 1–100（默认 50），`after` 跨用户且只要求记录仍可见，否则 400；其余用户和所有 API Key 返回 403，不返回原始对话或私有元数据。`/agents` 返回筛选选项。

Agent 用[改进标记工具](../agents/tools-system.md#内置工具-记录改进线索)记录流程纠正，以 `source=agent` 出现，没有 `rating`。

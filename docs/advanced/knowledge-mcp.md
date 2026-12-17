# 知识库 MCP 接入

外部项目和 OpenCode 通过 Yuxi API 内置的 Streamable HTTP MCP 读取知识库。入口 `/api/mcp` 与 API 同进程、同域名、同端口，提供五个只读工具，不提供原件下载。客户端直连即可，不需要启用 Agent 插件。

## 服务地址

默认启用 Knowledge 时，启动现有 API 后即可连接：`docker compose up -d api`，本机默认地址 `http://127.0.0.1:5050/api/mcp`。按[可选关闭知识库](./deployment.md#可选关闭知识库)停用后路由不注册，请求返回 `404`，重新开启后恢复同一入口。`/api/system/health` 和 `/api/system/ready` 都证明不了检索可用，要调用工具并核对返回的片段与来源。

### Host 和 Origin

`YUXI_MCP_ALLOWED_HOSTS` 是逗号分隔的 Host 白名单，默认 `localhost:*,127.0.0.1:*,api:*`，`:*` 匹配任意端口，Host 不在白名单返回 `421`；改环境文件后重新创建 API 容器，保留部署原有的 Compose 覆盖。

经 HTTPS 代理对外提供时，保留 `Authorization` 请求头和 `/api/mcp` 路径，并把代理传给 API 的 Host 加进白名单。带 `Origin` 的请求返回 `403`，浏览器端客户端不能直连。

### 自写客户端

传输无状态：每个请求独立鉴权并新建传输，不使用 `Mcp-Session-Id`，握手不是调用工具的前提。调用工具用 `POST`，带 `Content-Type: application/json`（缺失或类型不符返回 `400`）和 `Accept: application/json`（不含该类型返回 `406`）。响应是 JSON，不是 SSE。

## 配置 OpenCode

以下配置适用于 OpenCode 2.x。把完整 Key 存到 `~/.config/yuxi/knowledge-mcp.key`（权限 `600`），再合并进 `~/.config/opencode/opencode.json`：

```json
{
  "mcp": {
    "servers": {
      "yuxi-knowledge": {
        "type": "remote",
        "url": "http://127.0.0.1:5050/api/mcp",
        "oauth": false,
        "codemode": false,
        "headers": { "Authorization": "Bearer {file:~/.config/yuxi/knowledge-mcp.key}" }
      }
    }
  }
}
```

`opencode mcp list` 显示 `connected` 即握手与能力发现完成。分享排查信息时不要输出展开后的配置，其中可能包含完整凭据。OpenCode 1.x 的配置结构不同，以对应版本的 [OpenCode MCP 文档](https://dev.opencode.ai/v2/docs/mcp-servers/)为准。

## 五个只读工具

`list_kbs` 列出当前身份可见的知识库（`include_capabilities` 默认 `false`）；`query_kb` 按关键词检索正文片段，不匹配文件名，`kb_id` 可为单个 ID 或非空数组；`search_file` 按文件名找文件，指定知识库并省略 `query` 时列出文件；`find_kb_document` 在指定文件里定位关键词，返回命中行号和上下文；`open_kb_document` 按行窗口读原文，`line` 从 1 开始且优先于 `offset`。

握手返回的 `instructions` 和每个工具的 `description` 已写明参数选择、结果串联和分页方式。完整输入 Schema 由 `tools/list` 返回，字段默认值和取值范围见[知识库 HTTP 查询](./knowledge-base-api.md#外部查询接口)。文件类工具先确认能力：`search_file` 和 `find_kb_document` 需要 `supports_documents`，`open_kb_document` 需要 `supports_document_read`，用 `list_kbs` 带 `include_capabilities=true` 查询，不支持时返回 `400`。

`query_kb` 传数组时先校验全部目标库可见，任一不可见就不发起检索；各库并行检索，片段按目标库顺序拼接，不比较跨库分数；任一库失败则整次失败，不返回部分结果。每条结果用 `kb_id`、`file_id` 标明来源，分数、高亮和行号在 `metadata` 里。

成功响应同时提供 JSON 文本 `content[0].text` 和 `structuredContent`，错误结果没有 `structuredContent`。翻页用 `open_kb_document` 的 `next_offset`（下一次 `offset`，并省略 `line`）和 `search_file` 的 `has_more`（`offset` 加 `limit`）。正文窗口按 64 KiB 预算裁剪，可能短于请求的行数，按 `next_offset` 继续就能读全；单行超过上限时整次读取失败。

## 身份与权限

每次请求都经过 API 的 Key 认证依赖，检查绑定用户、权限级别和部门；每次工具调用再按该身份查询可见知识库。服务不缓存跨请求身份：Key 被撤销、禁用、过期或所属用户被删除后，下一次请求返回 `401`，已完成的握手不能继续使用。`agents` 级 Key 返回 `403`，登录 JWT 返回 `401`，Key 所属用户未绑定部门返回 `400`；`full` 级 Key 可用，可见范围仍按 Key 所属用户。

外部 API Key 按 Key 所属用户解析全部可读知识库，没有会话选择范围。平台内部 Agent 走同一地址，凭据是五分钟的短期委托，自动绑定当前用户和会话选择，机制见 [Agent 如何看到知识库](../mechanisms/knowledge-base.md#agent-如何看到知识库)。

## 失败处理

认证失败在进入 MCP 之前返回，正文是 API 的 `{"detail": ...}`；传输层失败由协议层直接拒绝。工具失败时 HTTP 状态仍是 `200`，`isError` 为真，正文是 `Knowledge tool failed (<状态>): <恢复指引>`，不含底层异常诊断。状态只有三种：`400` 是业务条件不满足，如缺少查询词、`patterns` 为空、知识库不支持该文件操作，核对参数与取值范围；`404` 是知识库不存在或当前不可见，重新 `list_kbs` 取有效的 `kb_id` 和 `file_id`；`500` 是未知服务故障，含单行超过正文窗口字节上限，稍后重试。字段缺失、类型不符、数值越界由协议层在调用工具前拦截，正文是 `Input validation error: <字段消息>`，没有状态码和恢复指引；注册之外的工具名返回 `Unknown knowledge tool`。

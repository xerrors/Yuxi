# WeKnora 接入 Yuxi：知识库连接器与 MCP 取舍

调研日期 2026-10-16。可以接入，两条路径代价不同：要让 WeKnora 出现在 Yuxi 知识库列表并复用同一套检索与片段引用，需新增调用 WeKnora REST API 的只读连接器；只想先让某个 Agent 用上一组 WeKnora 工具，现有出站 MCP 就能连接它的原生 Streamable HTTP 端点。两条路径都要求 WeKnora 独立运行，上传、解析、索引与同步由它管理，Yuxi 只消费检索结果。

本次调研未部署或连接 WeKnora 实例，也无实例地址和测试凭据；结论来自上游源码、官方文档与 Yuxi 基线源码阅读，真实连接、检索质量、SDK 协议协商与跨系统权限均未验证。本页“当前”指该基线；之后的飞书连接器与权限决定见[飞书只读连接器](../decisions/implemented/2026-10-16-feishu-readonly-connector.md)。

## 结论与适用假设

| 目标 | 路径 | 证据状态 |
| --- | --- | --- |
| 知识库列表可选 WeKnora，Agent 复用同一套检索与引用 | 在 [Yuxi 连接器入口](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/knowledge/factory.py) 新增只读 executor，自行实现请求与结果映射，调用 [WeKnora REST API](https://github.com/Tencent/WeKnora/blob/main/website-docs/04-api/01-api-overview.md) | `Inferred` |
| 先让某个 Agent 用上一组 WeKnora 工具 | 出站 MCP 只写配置，连接 [WeKnora 原生 MCP](https://github.com/Tencent/WeKnora/blob/main/website-docs/03-features/08-mcp.md) | 配置与传输 `Inspected`，真实连接 `Not run` |

替换内置知识引擎、由 Yuxi 上传管理 WeKnora 文档、或两边同时维护同一份知识，都不在本次范围。

## 证据基线

Yuxi 基线 `30d60bcd2348f5325ee8e3228ae78c6388cd9487`；WeKnora 以 [v0.8.3](https://github.com/Tencent/WeKnora/releases/tag/v0.8.3)（tag `3e22822c1d2397be730c458c7539d0eb8c113a24`）为准，并核对 main `2fbfb4471581cd5e7d731bc7a2d443fe7d8e95b5`。MCP 工具目录、认证中间件与检索入口在两者间无差异；文档管理路由、`resource_urls`、`parse_status` 只在 main 核对，以 v0.8.3 部署需在该 tag 复核。

## WeKnora 对外提供什么

### REST

业务 API 前缀 `/api/v1`，机器调用用 `X-API-Key`；受限 Key 按 capability 与知识库白名单授权，路由未声明 Key 策略时默认拒绝，只读集成只需 `retrieve`。外部主体 Header 需空间配置并显式传递，不代表两系统权限互通。

首期只需 `GET /api/v1/knowledge-bases`（列表受 Key scope 限制，用于核对远端 KB ID）与 `POST /api/v1/knowledge-search`（无会话；`query`、`knowledge_base_ids`、`match_count`）。`meta.rerank.outcome` 区分正常重排、未配置模型、模型失败降级与阈值过滤，HTTP 200 不等于检索效果通过，远端 score 也不等价于本地 Milvus 相似度。图片等资源可能返回 `resource://` 句柄，需另行鉴权；`resource_urls=public` 可转限时匿名链接，但受白名单限制的 Key 会被拒绝，首期不能假设图片 URL 可直接渲染。

### MCP

推荐内置 `/mcp/:endpoint_id`，Streamable HTTP 加 `Authorization: Bearer <endpoint_token>`，无需 Python 桥接；端点可限定知识库范围、工具白名单与限流，服务无状态。

12 个原生工具默认开启 9 个读取/问答工具（如 `search_knowledge`、`read_document`、`ask`），写工具默认关闭且需 `ingest` 权限，`add_document` 只接受 Markdown 内容或 URL；`search_knowledge` 的结果结构与 REST `SearchResult` 不同，不能共用反序列化假设。[工具目录](https://github.com/Tencent/WeKnora/blob/main/internal/types/mcp_endpoint_tools.go)

认证后合成的是端点机器主体，scope 由端点工具与知识库范围换算；知识库列表为空表示该空间全部，不是“无权限”。客户端无法仅凭固定令牌继承 Yuxi 当前用户的个人知识库授权，不同授权域需独立受限端点或另做身份映射。[MCP 认证](https://github.com/Tencent/WeKnora/blob/main/internal/middleware/mcp_endpoint_auth.go)

## Yuxi 的两个接入边界

### 知识库连接器

新增 WeKnora 类型可沿用 factory 扩展边界（现有 `milvus`、`dify`、`notion`，`DifyKB` 可参考），请求与结果映射需自行实现。`ReadOnlyConnectors` 的 `supports_documents=False`，继承它只能得到检索型来源，文档阅读 API、原文件下载与图谱不会自动出现在 Yuxi。[只读能力契约](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/knowledge/implementations/read_only_connectors.py)

本地可见性用当前用户权限与 Agent 选择的知识库求交集，知识工具执行时复查。正式连接器应把一个本地 `kb_id` 映射到固定远端 KB ID 并由后端强制写入请求，模型不能传入其他远端库；本地授权与上游 Key 白名单共同形成范围，REST 协议不负责同步权限。

引用收集只识别 `query_kb`、`open_kb_document`、`find_kb_document`、`web_search`。经 `query_kb` 输出规范片段可复用引用校验与撤权过滤，但不等于完整的原文预览与定位；普通外部 MCP 工具结果不会自动进入引用链。[引用 Owner](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/references.py)

### 出站 MCP

配置支持 `sse` 与 `streamable_http`，拒绝 stdio 与进程启动字段，连接 WeKnora 原生端点在配置与传输层面匹配；真实工具名保持上游名称，与其他工具同名时运行时显式失败。

执行授权会重查 Agent、账号、MCP 启用状态、禁用工具和 Skill 授权，但不会把 Yuxi 用户 ID 换成 WeKnora 主体，也不套用知识库 `share_config`：使用同一服务配置的人共享同一份固定远端凭据的权限，给部门私有知识配置全空间端点会绕开本地知识库隔离模型。[执行授权中间件](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/runtime/middlewares/authorization.py)

## 如何选，以及首期做到哪里

建议：正式外部知识来源走 REST 只读连接器，它能复用本地知识库目录、可见性与片段引用；原生远程 MCP 适合指定 Agent 的试用、Wiki 或远端工具调用，它共享固定 headers，当前不会进入知识引用链。

首期范围（`Inferred`）：增加 `weknora` 只读类型，配置服务地址、受限 REST Key 和一个远端知识库 ID，用 `POST /api/v1/knowledge-search` 取片段，由 Yuxi Agent 组织回答；文档管理与摄取由 WeKnora 负责，Yuxi 保留自己的 Agent、Turn/Run 与本地授权。不复制远端索引、不双写、不替换 Milvus。

只验证效果：在 WeKnora 建只暴露指定 KB、仅勾选检索阅读工具的端点，在 Yuxi 配置 `streamable_http`、`https://weknora.example.com/mcp/<endpoint_id>` 与 Bearer 令牌，再在目标 Agent 中选择该服务；端点令牌不能当 REST 的 `X-API-Key` 使用。

## 实施前的验证与未验证范围

当前证据只能证明扩展点与协议契约存在。最小联调：固定一个 WeKnora 版本和一个受限测试空间，用有唯一事实、预期答案明确的测试文档，从远端 Knowledge 详情与实际检索结果回读状态。

- REST 检索闭合：返回指定远端 KB 的片段，本地 `query_kb` 输出规范化 `file_id/chunk_id/source`；错 Key 失败，远端不可用不能伪装为空结果。
- 授权约束远端范围：仅一个本地用户可见该 KB，另一用户及撤权后调用被拒绝；修改远端 KB ID 或传入额外 `knowledge_base_ids` 不能扩大后端固定范围。
- 最小权限与引用：`retrieve` Key 能检索目标库，访问另一库与上传请求失败；引文与远端正文逐字匹配，撤权后不再展示。
- MCP 兼容：完成发现、工具目录、调用并回读片段；错误令牌、禁用端点、非白名单工具、越界 KB 均失败。
- 若后续增加写入：轮询真实 `parse_status`，覆盖解析失败、异步取消、重复上传、删除后不可检索；`finalizing` 时向量检索已可用，增强任务仍未结束。

`Not run`：REST/MCP/文件/权限联调、检索质量对比与浏览器验证均未执行。文档构建与仓库静态 gate 只验证文档结构与仓库约定，不验证 WeKnora 产品行为。

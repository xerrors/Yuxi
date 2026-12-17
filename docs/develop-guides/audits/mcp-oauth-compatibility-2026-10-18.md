# MCP OAuth 兼容性核对（2026-10-18）

> 记录日期为 2026-10-18，面向 MCP 集成维护者。核对对应当日实现快照（历史版本），之后的变更以 [MCP 机制](../../mechanisms/mcp.md)、[MCP 集成](../../agents/mcp-integration.md) 和源码为准。

## 结论与适用范围

当日客户端已实现授权码、S256、`resource` 参数和个人 token 隔离；发现后备与 AS 元数据顺序、challenge 的 scope 解析、动态注册的客户端认证方式、401/403 处理仍有协议差距，公网 HTTP 回调例外也没有关闭，因此不能声明完整兼容 MCP 2025-11-25。四项差距见[协议差距与修复边界](#协议差距与修复边界)，均可小范围修复；自动扩大授权范围属于产品行为，需要另行决定。该回调例外同样影响主站，关闭它要改回调部署，本轮没有做。

已证实结果：考勤示例本地 8 项测试通过，含真实 ASGI HTTP 断言；主站的远程个人授权、真实刷新和考勤调用已通过[主站 E2E 验收](./mcp-main-e2e-2026-10-18.md)。

未验证：无效 scope 的远端复测没有执行，scope 错误分类修正是否已在远端生效没有 HTTP 结果可以证明；Linear、Atlassian 只完成 challenge 与 PRM、AS 元数据回读，Sentry 只回读公开 AS 元数据，三者都没有完成真实授权；Notion 在主站因动态注册拒绝公网 HTTP 回调而失败，用户要求删除配置并停止联调，之后没有恢复。早期 localhost 实验（[个人 OAuth 接入核查](./mcp-personal-oauth-research-2026-10-18.md)）中 Notion 接受 loopback HTTP 回调，那里的成功授权不计入主站部署验收。

适用范围：只读对照 MCP 2025-11-25 Authorization、Notion 官方客户端说明与当日 OAuth 实现；不含供应商预设、凭据配置、动态注册写操作和用户授权。

## 协议差距与修复边界

结论来自 [MCP 2025-11-25 Authorization](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization) 与源码对照，属于 `Inspected`。

| 位置 | 核对结果 | 建议与负向 oracle |
| --- | --- | --- |
| `oauth_protocol.discover` | 无 challenge 时只请求带 MCP path 的资源元数据，缺少根路径后备；AS 只请求一类元数据 | 资源按 path、root 顺序，AS 按 OAuth insertion、OIDC insertion、OIDC appending 顺序；恶意 issuer、跨来源与缺少 S256 仍须拒绝 |
| `oauth_protocol.discover`、`oauth_service.start` | challenge 只用正则提取 `resource_metadata`，忽略 Bearer scheme、scope 与资源 `scopes_supported`；授权 scope 只取管理员字段 | 解析 Bearer challenge 并承认所需 scope；管理员策略不允许时明确拒绝，不静默忽略；无 challenge scope 时采用资源 scope；用不同的资源/AS scopes 证明不会请求 AS 管理权限 |
| `oauth_service.register_client`、`oauth_protocol.token_request` | DCR 固定请求 `none`，只保存 id/secret；兑换时依据 AS 支持列表重新挑认证方式 | 保存并遵循注册确认的认证方式；请求 none 后返回 secret 不应使兑换自行变为 basic |
| `oauth_runtime.PersonalMCPAuth` | 任意 401 将当前 token 标记重新连接；403 没有结构化的 scope 处理 | 401 保留当前 token 比较保护；403 `insufficient_scope` 明确提示所需 scope 和重新授权，保留与普通 403 的区别；自动权限升级另定产品行为 |

授权和兑换均发送 `resource=server.url`，不得因为供应商示例省略该参数而删除。严格资源相等与固定 issuer 是当前部署信任边界，资源元数据迁移到根路径时仍需校验其 `resource` 与实际配置匹配。发现端点的同来源限制比协议更严格，规范没有要求这些端点同源，本次候选的已核实授权端点均未要求扩大它；固定 issuer 可以保留，但不能用它解释缺少标准发现后备，若未来支持跨来源元数据或 AS endpoints，需要在真实网络信任边界定义允许来源与 SSRF 控制。平台与资源账号各自独立，客户端不核对两个账号是否对应同一员工。CIMD 是规范推荐能力，当前配置不托管元数据文档，已有静态 URL client_id 可由部署自行托管；实验 allowlist 放行公网 HTTP 是显式测试例外。

## 考勤示例的通用部分与不足

- 结构：考勤由独立 YuxiAuth 仓库的 `examples/attendance/server.py` 拥有，FastMCP 只作为资源服务器，`EmployeeTokenVerifier` 验证 RS256 签名、issuer、audience、有效期与 subject；查询工具只接受日期，SQL 始终使用已验证的 issuer 与 subject，模型不能提交员工 ID 覆盖它。Keycloak 模板预注册 confidential client、固定回调与 S256，`sslRequired=none` 只服务于实验装配。
- SDK 与测试：PRM 与 challenge 来自 Dockerfile 固定的 `mcp==1.30.0`，[Bearer middleware](https://github.com/modelcontextprotocol/python-sdk/blob/v1.30.0/src/mcp/server/auth/middleware/bearer_auth.py) 对无效 token 返回 401 invalid_token、对签名有效但 scope 不足返回 403 insufficient_scope，challenge 没有推荐的 scope 参数。测试通过 ASGI HTTP 边界核对无 token→401+resource_metadata、缺 scope→403，以及两个员工各自读回自己的记录。
- 已证实结果：主任务执行结果为 8 passed；恢复缺 scope 提前拒绝分支后，HTTP 403 oracle 实际收到 401 并失败，还原后再次 8 passed。修正已提交至独立私有仓库 YuxiAuth（提交 `69e7bdf`），8 项示例测试及 10 项配置/迁移测试通过，独立 Reviewer 已复跑。
- 不能证明的事：scope→audience 映射没有证明任意 `resource` 参数均被 AS 动态校验；主站 E2E 没有重建考勤容器，scope 错误分类修正是否已在远端生效没有 HTTP 结果可以证明。

## Notion 的核实结果

[Notion 官方客户端指南](https://developers.notion.com/guides/mcp/build-mcp-client) 确认地址 `https://mcp.notion.com/mcp`，支持 DCR 与 PKCE；指南有两处不能直接作实现 oracle：资源发现示例构造根 `/.well-known/oauth-protected-resource`，说明文字却列 `/mcp/...`；PKCE 元数据缺失时示例仅告警，而 MCP 2025-11-25 要求拒绝继续。[AS 元数据](https://mcp.notion.com/.well-known/oauth-authorization-server) 支持 S256、none/basic/post 与 CIMD，其 `scopes_supported` 含 `default` 和 `ema_issuer:manage`，不构成自动请求管理 scope 的依据。

两处网络结果：子 Agent 的宿主 Python 只读探针返回 Cloudflare 1010、403，只说明该探针的边缘网络拒绝了请求；主任务此前在 API 容器内已真实获得 Notion GET 的 401 challenge 与 metadata GET 200。执行环境不同，最终用户授权仍未完成，不能声称 Notion 已接通。主站真实注册返回 HTTP 400 `invalid_redirect_uri`，原因是公网 HTTP 回调，远端要求 HTTPS 或 loopback HTTP；用户明确选择删除已配置 Notion，后续不继续注册、授权或变更回调部署。

## 真实远程验证候选

以下端点用于人工配置和后续验证，不进入内置配置；DCR 可发现不等于任意回调已被接受。

| 候选 | 入口与条件 | 判断 |
| --- | --- | --- |
| Linear | [官方说明](https://linear.app/docs/mcp)：`https://mcp.linear.app/mcp`，支持 DCR，需账号授权；只读可配 `read` scope 或 `/mcp/readonly` | `Inferred`：none+S256 吻合；401、PRM、AS 已回读；授权、refresh、工具调用 `Not run` |
| Sentry | [官方入口](https://mcp.sentry.dev/)：`https://mcp.sentry.dev/mcp`，支持按 org/project 加路径，需账号 | `Inferred`：公开 AS 元数据提供 `/oauth/register`、`/oauth/token`、none/basic/post、S256；资源发现未确认，直连被 Cloudflare 1010 拒绝 |
| Atlassian | [官方当前入口](https://support.atlassian.com/atlassian-ai-gateway/docs/get-started-with-the-atlassian-remote-mcp-server/)：`https://mcp.atlassian.com/v2/mcp`，需账号与站点权限，回调有 domain allowlist 条件 | `Inferred`：v2 PRM 指向独立带 path 的 issuer，当前 OAuth insertion 与同来源 token/DCR 可覆盖；需配置正确 issuer 和 scopes；未执行注册、consent、refresh 或工具调用 |

已证实的回读：Linear 无授权 GET 返回 401，challenge 指向 [path PRM](https://mcp.linear.app/.well-known/oauth-protected-resource/mcp)，scope 为 `read write`，resource 为 `https://mcp.linear.app/mcp`；根 PRM 的 resource 是根 URI，不能当成 `/mcp` 的等价资源绕过校验。Atlassian v2 无授权 GET 返回 401，challenge 指向 [v2 PRM](https://mcp.atlassian.com/.well-known/oauth-protected-resource/v2/mcp)，issuer 为 `https://auth.atlassian.com/VCeDsk8ZHncYF1g234fKtc4lNipbBhu3` 并公布资源 scopes；MCP 主机根 AS 元数据另有旧 issuer，不能替代 v2 PRM 的授权信任根。

## 证据与未验证范围

- 归属与复核：主任务执行了考勤本地测试，并在 API 容器内取得 Notion 的 401 challenge、元数据 200 和 register 的 400；本子 Agent 只做只读探针和修改后 server/test 的回读，没有执行测试或外部写操作。10 项配置/迁移测试的位置本记录没有写。外部锚点只有独立私有仓库 YuxiAuth 的提交 `69e7bdf`，仓库外无法复核。
- 已核对材料（`Inspected`）：当日 OAuth 源码、考勤示例、Keycloak 模板、SDK v1.30.0 官方源码与上述公开页面和 JSON。公开元数据只证明发现接口结构，不证明 DCR、token 或工具可用。
- 未执行（`Not run`）：外部 DCR POST、token 兑换、refresh、工具调用和账号授权；本地考勤测试未替代远程部署验证，不发布端到端兼容结论。
- 当时的部署状态：其他服务的 OAuth 配置保持不变，Notion 未恢复。

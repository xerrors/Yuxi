# 远程 MCP 个人 OAuth 接入核查

> 2026-10-18，面向 MCP 维护者，覆盖隔离环境与实验部署。Yuxi 当前行为由 [MCP 集成](../../agents/mcp-integration.md) 及实现拥有。

## 结论

个人 OAuth 能接通远程 MCP：Notion 在隔离环境完成元数据发现、动态注册、浏览器授权和 65 项工具发现；Keycloak 保护的考勤资源经两名虚构员工浏览器授权后由 worker 取得各自记录。平台 OIDC 登录与 MCP 授权分别签发 token，企业共享 IdP 可复用浏览器会话，资源服务器仍需独立 audience。隔离环境回调为 localhost、主站为公网 HTTP，Notion 动态注册接受前者、拒绝后者，主站处置见[兼容性核对](./mcp-oauth-compatibility-2026-10-18.md)。

## GitHub 与 Notion

GitHub 入口 `https://api.githubcopilot.com/mcp/`：无动态注册，官方建议 GitHub App，也支持 OAuth App，组织策略可能要求安装或审批；客户端以 Bearer 传入用户 access token。只读探测确认挑战声明 `https://github.com/login/oauth`、元数据支持 S256，用户授权与组织资源读取未验证。

Notion 入口 `https://mcp.notion.com/mcp/`：支持动态注册且必须保存注册结果；refresh token 须串行刷新并原子持久化，不同 worker 不能同时使用旧 token。`notion-get-self` 返回非空且 `isError=false`；Cloudflare 拒绝未重现，不能推断所有网络可达。

## 企业资源与 Keycloak

[MCP 授权规范](https://modelcontextprotocol.io/specification/2025-11-25/basic/authorization)要求 PKCE、资源元数据发现和目标资源绑定。实验用 optional scope 把考勤 MCP URL 写入 access token audience；资源服务器校验签名、issuer、audience、有效期和 scope，audience 正确但缺员工 subject 的 token 被拒。Keycloak 26.8：自定义 `clientScopes` 后必须显式提供并绑定 `profile`、`email`、`basic`，考勤客户端的 `basic` 用 subject mapper 签发员工 subject。

## 证据边界

集成测试覆盖状态、连接世代和刷新竞争；考勤测试用真实 RSA 签名证明错误 audience、issuer、scope 和员工缺失被拒；两者不能替代真实 Keycloak 与 worker E2E 的部署验收。写操作及供应商撤销/重连未验证。

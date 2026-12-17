# Generic OIDC 生产安全：协议证据与最小方案

## 结论与限制

2026-10-13 的研究为 FastAPI/Vue 的 generic OIDC 安全补齐找到官方依据，并给出真实 Keycloak 的验收方向。方案可以很小：固定 issuer、一个 confidential client、授权码加 PKCE S256，state、nonce 和 verifier 绑定发起浏览器，身份按 issuer 与 sub 持久绑定，本地会话可撤销。

- 状态 `Inspected`：读过 OIDC Core/Discovery、OAuth Security BCP、双向注销规范、Keycloak 文档和对应 Yuxi 源码；真实 Keycloak、浏览器、数据库迁移和负向测试为 `Not run`，由主任务执行，未读取凭据，未操作远端账号。
- 候选方案在研究时尚未实现，本页不构成生产就绪认证。
- 范围是授权事务、身份验证、身份绑定和会话注销；目录同步、SCIM、组织权限映射、IAM 管理台、动态多 IdP 选择和 IdP 部署平台不在范围内。
- 验收只看三项证据：真实协议拒绝、数据库中身份与会话的回读、浏览器登录结果。

生产配置由[第三方认证参考](../../advanced/third-party-auth.md)拥有，实验拓扑见[Keycloak 联调研究](./keycloak-oidc-lab-research-2026-10-13.md)。除下一节外，正文是研究原文。

## 研究之后的落地情况（阅读指引，不属于 2026-10-13 研究原文）

- 建议已在同日落地，实现与验证结果见[OIDC 登录的协议、身份与会话边界](../decisions/implemented/2026-10-13-oidc-production-boundaries.md)；上一节的 `Not run` 是研究当时的状态，实际结果与未验证范围以该决策为准。
- 源码定位记录的是研究当时的实现：按原始用户名绑定和恢复删除用户的分支已移除，现在只按已验证的 issuer 与 sub 开户或复用，已注销、已锁定和非 human 账号拒绝登录。
- 三处取舍与本页建议不同：签名算法不固定 RS256，接受 discovery 声明的 RS256、RS384、RS512、ES256、ES384、ES512；登录兑换码绑定浏览器，但 60 秒内可重复兑换，每次重新核对 PostgreSQL 中的账号和会话撤销状态；Yuxi 退出只撤销本地会话，不访问 end_session，见[本地退出决定](../decisions/implemented/2026-10-13-yuxi-local-logout.md)。
- 2026-11-14 另有[独立的 OIDC 身份提供端](../decisions/implemented/2026-11-14-oidc-provider.md)，方向相反，与本页无关。

## 授权事务如何绑定发起浏览器

[OAuth Security BCP §2.1–2.1.1](https://www.rfc-editor.org/rfc/rfc9700.html#section-2.1) 要求防 CSRF 与授权码注入：public client 必须 PKCE，confidential client 推荐 PKCE；挑战或 nonce 按事务生成并绑定发起浏览器；state 绑定浏览器且单次使用；客户端必须避免开放重定向。

后端生成 state、nonce、verifier，浏览器只收到随机事务绑定 cookie 和 IdP 跳转 URL，服务端短期记录绑定摘要、预期 issuer/client/callback、nonce、verifier 和已校验的返回路径。生产 cookie 用 Secure、HttpOnly、SameSite=Lax，对应顶层 GET callback；改 form_post 必须重新验证跨站 cookie 行为。

state 在一次原子操作里核对绑定并消费，先 GET 再 DEL 会留并发窗口。state 未知、过期、绑定不符、重复使用，或 IdP 返回 error callback，都不得建立会话；Cookie 不符时不消费另一浏览器的事务，否则旁观者能抢先作废别人的登录。交给 Vue 的短期兑换码同样绑定浏览器且原子单用，否则攻击者能把自己的兑换链接发给受害者完成登录替换。暂态可复用 Redis，不可用时登录失败，不退回进程字典。生产启用 S256 并在 Keycloak client 强制 S256，缺失或错误 verifier 均须失败。[Keycloak PKCE 设置](https://www.keycloak.org/docs/latest/server_admin/index.html#_oidc_clients)

## 哪些远端数据可以成为登录身份

[OIDC Core errata 2 §2、§3.1.3.7](https://openid.net/specs/openid-connect-core-1_0.html#IDTokenValidation) 规定：精确匹配 issuer；aud 含 client 且其他 audience 可信；exp 未到期；发起时有 nonce 则返回值必须一致；iat 的可接受范围由 RP 决定。errata 2 对 azp 按扩展处理，出现时校验为本 client 是可采用的规则，不能把旧版多 audience/azp 描述写成当前通用 MUST。

建议 profile：sub、iss、nonce 非空，aud 形状合法，时间为数值；用可信 JWKS 验签，拒绝 none、HMAC 和未协商算法；aud 只指向本 client，azp 出现时必须匹配；拒绝未来的 iat，允许小幅时钟容差。只接受单一 audience 是本地严格选择，接入其他 audience 前须说明其信任来源。Core 对直接走 TLS 的 token 响应给了签名校验豁免，本方案主动不用，让 HTTP 实验与生产走同一条验证路径。

at_hash 存在就验证、缺失可接受；UserInfo 的 sub 必须与已验证 ID Token 的 sub 精确相等；验证完成前不写账号、不建部门、不发 Yuxi JWT。[Core §3.1.3.8](https://openid.net/specs/openid-connect-core-1_0.html#CodeFlowTokenValidation)、[Core §5.3.2](https://openid.net/specs/openid-connect-core-1_0.html#UserInfoResponse) 验证后的身份对象交给 identity service，取展示名、邮箱或部门时禁止覆盖已验证的 issuer/sub/nonce。

## Discovery 与 JWKS 的信任从哪里开始

[Discovery §3、§4.3、§7.1](https://openid.net/specs/openid-connect-discovery-1_0.html#ProviderConfigurationValidation) 要求 discovery 的 issuer 与预配置 issuer、ID Token iss 一致，issuer 不含 query/fragment；授权、token、UserInfo、JWKS 端点用 HTTPS 并校验证书，失败的数据不能继续使用。

信任从管理员配置的完整 issuer 开始，大小写、路径和尾斜线保留明确语义。加载时一次性校验所需字段、URL 结构和 HTTPS，通过后发布完整 metadata；拒绝带 userinfo 或 fragment 的 URL 和 HTTPS 降级；设超时和响应大小上限，不跟随未验证的重定向；显式覆盖端点走同一验证边界。本地 HTTP 联调例外须由已有开发环境边界或显式实验配置开启，默认生产仍要求 HTTPS 与证书校验，并在真实测试结果里声明未验证生产 TLS。

[Core §10.1.1](https://openid.net/specs/openid-connect-core-1_0.html#RotateSigKeys)：按 issuer 缓存 JWKS，未知 kid 最多受限刷新一次，仍无可信匹配密钥则拒绝；按签名用途、算法和类型匹配密钥，不从 token 的 jku/x5u 建立新信任；刷新加冷却并合并并发请求，防止随机 kid 放大 IdP 请求。次数、TTL 与冷却是实现预算，规范不给通用秒数。

## 持久账号和删除状态由谁决定

[Core §5.7](https://openid.net/specs/openid-connect-core-1_0.html#ClaimStability) 以 issuer 与 sub 的组合为稳定标识，邮箱和 preferred_username 没有同等保证。建议在 identity repository 唯一约束中保存这对值与本地 user_id：重复登录复用同一用户，issuer 不同而 sub 相同保持隔离；重命名不改变所有权，用户名碰撞不自动绑定已有账号；存量绑定迁移须有明确证据。

本地删除或禁用由 Yuxi 业务决定：保留绑定指向的删除记录或持久拒绝标记，登录时查到即拒绝；自动创建只处理未登记的外部身份，否则只删绑定等于允许同一外部身份重新开户。规范没有要求自动恢复已删除账号，“禁止自动恢复”来自本地管理语义。

研究当时的源码定位：[OIDC 登录 service](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/identity/services/oidc.py)、[OIDC 协议客户端](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/infrastructure/oidc/client.py)、[OIDC 领域模块](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/identity/oidc.py) 分别负责登录与本地 JWT、discovery/token/UserInfo 请求、登录暂态与配置。链接跟随 `main`，打开后是研究之后的实现；研究时的工作区没有记录提交，无法按链接复原当时的分支。当前实现与迁移以[决策](../decisions/implemented/2026-10-13-oidc-production-boundaries.md)为准。

SCIM 是独立的资源管理协议；全量成员、组织变动和离职同步需要独立的目录生命周期需求，当前不增加 SCIM 服务，也不读取 Keycloak 管理员凭据。[SCIM RFC 7644 §3](https://www.rfc-editor.org/rfc/rfc7644.html#section-3)

## 双向注销如何真正撤销本地权限

[RP-Initiated Logout §2](https://openid.net/specs/openid-connect-rpinitiated-1_0.html#RPLogout) 定义浏览器跳转到 end_session_endpoint，可带 id_token_hint、已登记的 post_logout_redirect_uri 和 state；无 hint 时 OP 需用户确认。注销时先持久撤销本地会话再启动 OP 注销，远端失败不能恢复本地会话；返回关联用独立短期 state 验证，返回页不产生新登录。hint 保存在服务端会话，日志不记录其内容。

[Back-Channel Logout errata 1 §2.4–2.8](https://openid.net/specs/openid-connect-backchannel-1_0.html#Validation) 要求签名 Logout Token，含 iss、aud、iat、exp、jti、events，至少有 sub 或 sid；禁止 nonce 和 alg=none；jti 接收去重是 OPTIONAL。sid 缺失时注销该 issuer/sub 的全部会话，已注销的会话按成功处理；无效 token 返回 400，成功返回 200。

本地会话保存 issuer、sub、OP sid 和独立 session_id，本地 JWT 引用 session_id，每次鉴权查询未撤销会话及账号状态。sid 存在时只处理同 issuer 的该 sid，sub 同时存在则一并匹配，不能因 sid 查无结果扩大成该用户全部会话；仅 sub 时处理该 issuer/sub 的全部本地会话；密码登录或其他 issuer 的会话不受同名 sub 影响。jti 去重与撤销在同一数据库事务中完成；先在 Redis 标记已处理再撤销 PostgreSQL 会话，会留下重试被去重而用户仍在线的窗口。

exp 必须存在且有效，iat 接受窗口和时钟容差固定且可测；typ=logout+jwt 是推荐值，联调前不当成强制值。Keycloak 的 logout token 字段与 sid 开关见[26.8.0 DefaultTokenManager](https://github.com/keycloak/keycloak/blob/26.8.0/services/src/main/java/org/keycloak/jose/jws/DefaultTokenManager.java)与[Keycloak 管理指南](https://www.keycloak.org/docs/latest/server_admin/index.html#_oidc-logout)，实际输出仍须联调核对。Keycloak 用户 enabled=false、Keycloak 会话注销、Yuxi 本地账号禁用是独立动作，不能假设改一个字段必然发注销事件；未到达的 backchannel 通知不会自动触发撤销。

## 最小方案用什么证据验收

由现有 protocol client、identity service/repository、鉴权依赖和 Vue 登录/退出入口闭合行为，Schema 变更交给现有 migration Owner；先验证授权与身份绑定，再接入可撤销会话的注销。不允许推测已有数据的 issuer，存量 sub-only 绑定必须有可问责的迁移来源，无法确定的绑定显式拒绝。

| 边界 | 正向证据 | 负向案例 |
| --- | --- | --- |
| 授权事务 | 两个 API 实例间完成同一次真实登录 | 换浏览器使用 callback 或兑换链接；并发消费同一 state/兑换码；过期；缺失或错误 verifier |
| Token 与 UserInfo | 真实 Keycloak 签名、声明及本地用户回读 | 错误签名、nonce、issuer、aud、azp、iat/exp、at_hash，UserInfo sub 替换 |
| Metadata 与旋转 | 可信 discovery 和真实新增 kid 后登录成功 | issuer 不符、HTTP 生产端点、恶意重定向、未知 kid、刷新不可达 |
| 账号绑定 | 同一 issuer/sub 重登 user_id 不变 | 不同 issuer 同 sub、同名不同 sub、删除或禁用后重登 |
| 本地及 RP 注销 | 旧 Yuxi JWT 访问真实业务 API 被拒绝 | OP 注销失败仍保持本地撤销；伪造返回 state 不建立会话 |
| Backchannel | 管理员注销后回读本地撤销状态，旧 JWT 立即拒绝 | 篡改 token、缺 exp/jti/events、含 nonce、错误 issuer/aud、sid/sub 不符、重放、撤销事务失败再重试 |
| 注销隔离 | 同用户两个 sid、另一用户及密码登录会话可分别读取状态 | 注销一个 sid 不影响其他 sid；sub-only 仅影响同 issuer/sub；伪造 token 不改任何会话 |

真实 IdP 证明协议互通，定向签名 fixture 构造错误声明，真实 HTTP 与数据库结果证明拒绝及副作用边界。未知 kid 的成功旋转至少需要一次真实 Keycloak 密钥更新。浏览器须经协议回调完成登录，不能用测试直接写数据库会话替代主链路。

## 文档检查（2026-10-13 研究当时的记录）

`python3 scripts/verify_engineering_contracts.py` 通过；`python3 -m unittest scripts.test_verify_engineering_contracts` 通过 64 项测试；在 `docs` 执行 `pnpm run build` 成功，存在 bundle 大小提示；本页相对链接、12 个外部规范锚点及末尾换行均核对通过；`git diff --check -- docs/develop-guides/audits/oidc-production-security-research-2026-10-13.md` 通过。检查只证明研究文档结构与链接有效，不证明产品协议验收通过。

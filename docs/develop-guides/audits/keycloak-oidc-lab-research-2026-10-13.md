# Keycloak 本地统一认证实验：官方协议与 Yuxi 适配核对

核查日期 2026-10-13。实验在独立本地环境用官方开源 Keycloak 模拟统一认证中心，验证 Yuxi 的登录、身份绑定和禁用用户边界。范围不含生产 IdP 部署、LDAP、飞书桥接、商用套餐、多企业管理或全量成员同步。Yuxi 当前配置由[第三方认证参考](../../advanced/third-party-auth.md)拥有。

## 结论与使用限制

补注（2026-12-17）：正文保留核查当时的原文、外部依据和日期；与当前实现不一致的三处带 2026-12-17 注记。

- 当时要判定：官方 Keycloak 26.8.0 能否在独立本地环境充当统一认证中心，让现有 Yuxi OIDC 客户端完成登录、身份绑定和禁用用户边界联调，且版本、导入、网络和协议条件可追到官方来源。
- 有依据的只有来源核对，状态 `Inspected`：版本与 digest、导入语义、hostname v2、client 属性键名、Admin CLI 与 Admin REST 资源、26.8.0 源码里启用状态的检查位置、注销语义。
- 没有访问运行实例：镜像未拉取或启动，realm 未导入，discovery 未访问；授权码兑换、UserInfo、本地账号回读、停用与恢复、S256/ID Token/注销的正向与负向验证全部 `Not run`，逐项见[实验验收与本次检查](#实验验收与本次检查)。
- 仍然适用的取舍：单一 issuer、固定版本与 digest、专属 realm 与临时数据目录、用 `enabled=false` 代替删除成员、把“IdP 拒绝新登录”和“本地会话终止”当作两个验收结果。
- 2026-12-17 只读源码核对（`Inspected`，未运行）显示正文三处描述已变化，见各节注记；照原文搭实验前先核对[第三方认证参考](../../advanced/third-party-auth.md)的当前要求。

## 稳定镜像与启动导入

最新正式版本 `26.8.0` 发布于 2026-10-01，`prerelease=false`；同一标签在 2026-10-10 重建过，实验同时固定版本和 digest。本次未拉取或启动镜像。[正式 Release](https://github.com/keycloak/keycloak/releases/tag/26.8.0)、[官方 Quay 标签元数据](https://quay.io/api/v1/repository/keycloak/keycloak/tag/?specificTag=26.8.0)

```text
quay.io/keycloak/keycloak:26.8.0@sha256:27b3230fbabb8c9ff3c66c864cf09dcd8a41aca82e5100679d109ef0eeb05741
```

本地服务用 `start-dev --import-realm`，bootstrap 管理员来自 `KC_BOOTSTRAP_ADMIN_USERNAME`、`KC_BOOTSTRAP_ADMIN_PASSWORD`。realm 文件挂入 `/opt/keycloak/data/import/yuxi-lab-realm.json`，client secret 和测试密码用 `${ENV_NAME}` 占位符从容器环境注入，仓库只存占位符。[容器启动与导入](https://www.keycloak.org/server/containers)、[导入命名与环境占位符](https://www.keycloak.org/server/importExport)

启动导入会跳过已存在的 realm，改文件后单纯重启不更新。重复实验用专属临时数据目录重建实例，或对专属 `yuxi-lab` realm 显式执行管理更新，不能用重新导入覆盖共享 realm。`start-dev` 只用于本地实验。

镜像运行用户是 UID 1000、GID 0。导入目录及其父目录要允许该用户遍历，JSON 文件要允许读取；宿主机上属于另一 UID 的 `0700` 目录会挡住读取。[26.8.0 容器 Dockerfile](https://github.com/keycloak/keycloak/blob/26.8.0/quarkus/container/Dockerfile)

## 浏览器和 API 使用同一个 issuer

hostname v2 用显式 URL 定义公开端点和 issuer，默认 `hostname-backchannel-dynamic=false`，且不替代监听端口。建议全程用一个固定名称和端口，否则 browser 走 localhost、API 走 service name 时会出现 discovery 不可达或 issuer 不一致。[Hostname v2](https://www.keycloak.org/server/hostname)、[OIDC issuer 精确匹配规则](https://openid.net/specs/openid-connect-core-1_0.html#IDTokenValidation)

建议配置（尚未在当前机器实施）：`auth.yuxi.test` 映射到 `127.0.0.1`；`KC_HOSTNAME=http://auth.yuxi.test:8780`，`KC_HTTP_PORT=8780`，发布 `127.0.0.1:8780:8780`，网络 alias 同为 `auth.yuxi.test`；Yuxi issuer 是 `http://auth.yuxi.test:8780/realms/yuxi-lab`，回调是浏览器实际访问的 `http://localhost:5173/api/auth/oidc/callback`。同一名称在浏览器侧和容器侧可解析到不同地址，但 URL 字符串、端口和 realm 必须一致。[Compose 网络与端口](https://docs.docker.com/compose/how-tos/networking/)

验收应从 API 容器与浏览器分别读取 discovery，核对 `issuer`，并验证 authorization、token、userinfo、JWKS URL 可达，不能只检查容器存活。HTTP 只用于已约定的开发验证，不构成生产 HTTPS、代理信任或证书配置验收。

## 最小 realm 与 confidential client

实验用单独 `yuxi-lab` realm、一个 `yuxi-web` confidential client 和两名虚构成员。client 开启 Standard Flow，关闭 Implicit Flow、Direct Access Grants 和 Service Accounts，认证方式为 Client ID and Secret。Yuxi 当前用表单请求，对应 `client_secret_post`，不要把 client 限制为仅 Basic。[OIDC 授权码](https://www.keycloak.org/securing-apps/oidc-layers)

候选 realm 字段来自 [Admin REST representations](https://www.keycloak.org/docs-api/latest/rest-api/index.html)，两个 attributes 键名由 [26.8.0 OIDCConfigAttributes](https://github.com/keycloak/keycloak/blob/26.8.0/server-spi-private/src/main/java/org/keycloak/protocol/oidc/OIDCConfigAttributes.java) 拥有。`${...}` 应原样保存，不能由 shell 或 Compose 提前替换成凭据；`sslRequired=none` 只允许本地 HTTP 实验。导入后回读 client、用户和实际 profile/email scopes，不依赖导入日志；回调和 logout 返回地址要准确登记，不需要开放任意 Web Origins 或全域通配符。

PKCE 选项为空时，Keycloak 仅在 client 发来相应参数时应用 PKCE；设为 S256 后必须提供 challenge/verifier。核查当时 Yuxi 源码没有这些参数，含 S256 的候选会让授权失败，所以基线显式省去该属性，S256 候选只用于列明后续生产协议的适配条件；基线结果不能写成 S256 验证通过。

注（2026-12-17，`Inspected`，未运行）：当前实现已在授权请求里发送 `nonce` 和 S256 `code_challenge`，兑换时带 `code_verifier`（`backend/yuxi/modules/identity/services/oidc.py`）。候选 realm 保留或省去该属性都不会再因缺少参数而授权失败，“基线显式省去”的前提已不成立；基线结果仍不能写成 S256 验证通过。

## 初始化与状态变更的自动化路径

最少工具路径是启动导入建立 fixture，再用容器自带的 `kcadm.sh` 修改状态并回读；Admin CLI 使用同一套 Admin REST API 并负责管理 token。管理员凭据只用于初始化与测试控制，普通 Web client 关闭 service accounts，Yuxi 只接收 client secret。[Admin CLI](https://www.keycloak.org/docs/latest/server_admin/index.html#admin-cli)

`kcadm.sh config credentials` 建立管理会话后，`get users -r yuxi-lab -q username=lab-alice --fields id,username,enabled` 取内部 ID，`update users/<user-id> -r yuxi-lab -s enabled=false` 禁用，再回读证明最终状态；恢复用 `enabled=true`，终止会话对 `users/<user-id>/logout` 执行 `create`。已有 HTTP fixture 时可直接调 Admin REST：`POST /admin/realms` 建 realm，`POST .../users` 建用户，`PUT`/`GET .../users/{id}` 更新与回读，`POST .../users/{id}/logout` 终止 IdP 会话。`clientId=yuxi-web` 与管理资源 ID 不同，用户名与用户 ID 也不同，须先查对象再用内部 ID。

## 登录、ID Token 与注销的适配边界

候选请求带 `openid profile email`、一次性 state、与浏览器授权事务关联的 nonce 和 S256 challenge；兑换时用同一个 callback、client secret 和 verifier，verifier 和 nonce 由发起授权的那笔事务保管。[OIDC Token Response 与 nonce 校验](https://openid.net/specs/openid-connect-core-1_0.html#IDTokenValidation)

本地 HTTP 实验按 JWKS 验证 ID Token 签名并限制算法，核对 `iss` 等于完整 issuer、`aud` 包含本 client、`exp` 未到期、nonce 一致，UserInfo `sub` 与 ID Token `sub` 相同后再关联账号。实验为 HTTP，不能用 OIDC Core 对直接 TLS 响应的签名校验选择省去验签。

核查当时的 Yuxi callback 只读 access token 和 UserInfo，未消费 ID Token，没有 JWKS 与 issuer/audience/nonce 校验，state 与短期兑换 code 存在进程内存，随后签发另一个 Yuxi 本地 JWT。基本互通、完整 OIDC 校验、多实例暂态和本地会话撤销要分别验证，不能由 provider 正确签发推定应用已执行校验。

注（2026-12-17，`Inspected`，未运行）：当前实现已消费 ID Token，按 discovery 的 JWKS 验签，核对 issuer、audience、nonce 和 `at_hash`，并要求 UserInfo `sub` 与 ID Token 一致；state 和兑换结果存 Redis。本地 JWT 仍由 Yuxi 自己签发。

标准注销使用 discovery 的 `end_session_endpoint`，浏览器携带 `id_token_hint` 和准确登记的 `post_logout_redirect_uri`；使用返回地址时需有 client_id 或 id_token_hint，无 hint 可能出现用户确认页。应用先结束本地会话，再结束 IdP SSO 会话。[RP-Initiated Logout](https://www.keycloak.org/docs/latest/server_admin/index.html#_oidc-logout)

核查当时 Yuxi 有 logout URL helper，但没有发现路由或前端调用，也没有保管 ID Token 作 hint。注销后本地会话结束、IdP 不再保持原 SSO、另一个 client 的注销传播，这三点都要用真实浏览器验证。Keycloak backchannel logout 会向已登记的 client URL POST logout token，应用要自行验签并按会话标识结束本地会话。

注（2026-12-17，`Inspected`，未运行）：logout URL helper 已移除。`POST /api/auth/oidc/logout` 由前端调用，只撤销当前本地会话并返回 `logout_url: null`，认证中心 SSO 会话不变；`POST /api/auth/oidc/backchannel-logout` 接收签名 logout token，验签、去重后按 sid/sub 撤销会话。ID Token 仍不保存，无法作 `id_token_hint`。

## 禁用用户与已签发 JWT 的区别

`enabled=false` 可模拟冻结/停用，不必删除成员。26.8.0 源码在 refresh token 兑换中检查用户启用状态，UserInfo 拒绝禁用用户，token introspection 也拒绝禁用状态；新认证与持续远端验证因此可观察到停用。这些是源码检查，尚未对运行实例执行。[TokenManager](https://github.com/keycloak/keycloak/blob/26.8.0/services/src/main/java/org/keycloak/protocol/oidc/TokenManager.java)

已发 JWT 的签名和 `exp` 不因远端账号字段更新而改变，仅做离线验证的应用拿不到新的用户状态；Sign out all active sessions 也不会让未到期的 access token 提前过期。introspection 是独立远端判定，只有 confidential client 可调用。[用户会话与 access token 边界](https://www.keycloak.org/docs/latest/server_admin/index.html#managing-user-sessions)

Yuxi 登录后自行签发本地 JWT，后续请求不再调用 Keycloak。“禁用成员后新的 Keycloak 登录被拒绝”与“原 Yuxi 会话立即终止”是两个验收结果；后者需要应用端持续状态校验、经过验证的 backchannel logout 或明确的本地撤销机制，不属于当前基线。恢复 `enabled=true` 只恢复 IdP 成员可用性，不授权恢复被本地管理员停用的账号。

## 实验验收与本次检查

基线验收：真实 Keycloak discovery、表单 secret 授权码兑换、UserInfo、本地账号和代表性资源回读、重复登录，以及 IdP 禁用后新登录被拒绝。PKCE、ID Token/nonce、双向注销和已有本地会话即时撤销的缺口如实记录，不能把基线结果写成生产 IdP 就绪。

| 观察项 | 本核查状态 |
| --- | --- |
| 固定版本与镜像 | Inspected |
| realm/client/users 导入 | Not run；仅检查官方契约与候选 JSON |
| 同 issuer 可达性 | Not run；未访问运行实例 |
| 现有 OIDC 互通 | Not run；仅只读源码 |
| 停用与恢复 | Not run；未操作用户 |
| S256/ID Token/logout | Not run；属于后续候选协议验收 |

本核查仅创建此研究页，未拉取镜像、创建账号、访问实验或生产凭据。最终运行结果由主任务实际执行的浏览器/HTTP/数据库证据补充。

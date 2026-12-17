# 接入 OIDC 登录

本页说明如何把 Yuxi 接到企业 OIDC 认证中心。前置条件：已初始化管理员、PostgreSQL 和 Redis，生产环境有 HTTPS 入口。配置入口是 API 进程读取的环境文件，改完重建 API 才生效。OIDC 默认关闭，本地密码登录始终保留。

OIDC 只决定登录身份。认证后 Yuxi 签发自己的登录 JWT，会话固定一小时，每次访问和结果兑换都回读账号与撤销状态。API Key 不依赖 OIDC 会话，见[API Key 接入](./api-key-integration.md)；浏览器退出接口只接受登录 JWT，API Key 调用返回 `403`。

## 注册认证中心客户端

创建 confidential 客户端，启用授权码流程和 PKCE S256，关闭隐式授权与密码直授，并登记：

| 设置 | 地址 |
| --- | --- |
| Redirect URI | `https://yuxi.example.com/api/auth/oidc/callback` |
| Back-channel Logout | `https://yuxi.example.com/api/auth/oidc/backchannel-logout` |

认证中心要能访问 back-channel 地址并发送带签名的 logout token，Keycloak 需启用 Backchannel Logout Session Required，否则收不到会话结束通知。discovery 的 issuer 必须与配置一致；ID token 受众只有当前 client，签名算法限 RS256/384/512 与 ES256/384/512；UserInfo 的 `sub` 与 ID token 一致。

## 配置与启停

密钥只放在受保护的 env file，不得提交或输出到日志：

```dotenv
YUXI_ENV=production
OIDC_ENABLED=true
OIDC_ISSUER_URL=https://auth.example.com/realms/company
OIDC_CLIENT_ID=yuxi
OIDC_CLIENT_SECRET=<private-client-secret>
OIDC_REDIRECT_URI=https://yuxi.example.com/api/auth/oidc/callback
```

| 变量 | 默认值 | 作用 |
| --- | --- | --- |
| `OIDC_SCOPES` | `openid profile email` | 必须含 openid |
| `OIDC_AUTO_CREATE_USER` | `true` | 无映射身份自动开普通用户，关闭则拒绝登录 |
| `OIDC_DEFAULT_DEPARTMENT` | `OIDC用户` | 新用户默认部门，1–50 字符 |

启用后启动即校验：缺 issuer、client ID、client secret 或回调地址，回调路径不是 `/api/auth/oidc/callback`，issuer 带查询参数或超过 512 字符，都会让 API 启动失败。`OIDC_USE_RAW_USERNAME=true` 或 `OIDC_DEFAULT_ROLE` 不是 `user` 同样阻止启动。

只有 `YUXI_ENV` 为 `production` 或 `prod` 时强制 HTTPS：配置的地址不是 HTTPS 会启动失败，discovery 返回的端点或 JWKS 不是 HTTPS 时获取登录地址返回 `502`。其他取值只适合本机或受控内网联调，公网只有 HTTP 时保持 `OIDC_ENABLED=false`。

所有 API 副本共用同一配置、JWT 密钥、PostgreSQL 和 Redis，改完重建：`docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --force-recreate api worker`。

## 账号与会话边界

Yuxi 用已验证的 `issuer + sub` 识别身份，不同 issuer 下的同一个 `sub` 是两个身份。首次登录自动创建普通用户，重复登录复用同一账号；不按用户名或邮箱合并账号，不恢复已注销用户，不授予管理员权限，部门声明只在开户时使用。目前没有自助账号绑定。

点击退出只撤销当前 Yuxi 会话，不结束共享 SSO。Back-channel 通知只撤销提供商与 sid/sub 都匹配的会话，先于登录回调到达时这次登录被拒绝。认证中心停用账号不保证发出通知，已签发的会话可以用到到期；要立即停用就结束认证中心会话并核对通知结果，或者停用 Yuxi 用户。已开始的任务不会因登录被撤销而取消。密码登录是独立凭据，Yuxi 主动退出会持久撤销当前密码 JWT。

空库由 `app-init` 建立含 OIDC 身份、会话、登出事件和本地 JWT 撤销表的 Schema；已有数据库按[部署指南](./deployment.md#_3-数据库与文件目录)核对版本后离线升级。

## 验收

1. 所有 API 读取同一配置，Redirect URI 与 issuer 精确一致，API 可访问 discovery、JWKS、token 和 UserInfo。
2. 走一次完整登录：新用户是普通用户，重复登录 ID 不变，同名本地账号不被合并，注销用户无法登录。
3. 退出后旧 JWT 返回 401；认证中心结束会话后 back-channel 返回成功且本地会话失效。排障时只提供错误类别和请求时间，不要分享回调 URL、cookie、JWT 或 token 正文。

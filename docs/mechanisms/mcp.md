# MCP 配置、个人授权与运行身份

管理员配置 MCP 服务，用户保存自己的凭证，worker 按运行身份装配工具，每次出站再复查身份与开关。

## 连接方式

无认证或共享 headers 支持 SSE 与 Streamable HTTP，由管理员配置并控制启停，身份匿名或共享。个人 Bearer / API Key 使用本人静态凭证；个人 OAuth 仅支持 Streamable HTTP。平台委托由业务模块提供连接与 SDK Auth，管理员控制开关；普通用户不能用实例管理员凭据，连接表不保存委托。

## 用户看到的状态

状态由后端按本人持久记录投影，前端不构成授权边界。

`not_required` 无需个人凭证；`disconnected` 未连接；`connected` 凭证或连接有效；`reconnect_required` 修订变化、远端 401 或刷新被拒，连接行保留、凭据清空，需重新填写或授权。

保存凭证只标记已配置，不访问远端；测试连接才用本人凭证发现工具。凭据无法解密时状态不变，调用失败并提示重连，更换 `YUXI_ENCRYPTION_KEY` 后旧连接同样。

`available` 需服务启用、部署可用且本人 `connected` 或 `not_required`；停用服务下普通用户只能清除本人连接。能力变化只在“警告”区显示 `mcp_unavailable`、`capability_limited`；单工具被拒只回工具错误，聊天继续。

## 授权、装配与出站

OAuth 回调只兑换 token 并暂存一次性结果，不立即发布。浏览器回到 MCP 页面后，当前 JWT 用户须在一分钟内确认归属，连接才发布为 `connected`；错误浏览器、过期或重放事务、期间切换账号都不能完成绑定。

Agent 直接选择普通 MCP，或经插件加载专属和共享连接，都以可信运行 uid 调用 `resolve_runtime_mcp_tools`；协作与定时运行使用已确定的执行用户，不从模型参数、Agent 创建者或管理员推导身份。

服务不存在、停用、部署不可用、未连接、修订失效或装配期间刷新被拒时，该服务的工具不进入目录。内置 server 的委托认证缺少可信 uid 或上下文不匹配时拒绝装配。目录由本次 Run 独占。

个人工具对象不缓存 token，每次出站回读数据库，`tools/call` 再复查工具开关；共享工具出站前核对加载时的配置与当前开关，旧共享对象不能绕过个人认证。

单服务发现或调用失败只关闭本 Run 中该 MCP 及仅靠相关插件开放的工具，其他工具保留，普通聊天继续；警告写入图状态 `warnings`，能力恢复时清空。

## 修订、世代与远端拒绝

切换 URL、传输、headers、API Key 请求头或授权配置会改变修订，同一事务推进所有个人连接的世代、清空凭据，并把仍为 `connected` 的改成 `reconnect_required`。配置改回原值也不能恢复旧授权或旧回调。

断开保留连接行、增加世代并清空凭据，旧回调和刷新不能恢复；替换凭证只推进本人世代。

静态凭证不自动刷新。远端 401 只撤销仍属于被拒世代的凭据，连接行保留并改成 `reconnect_required`；403 和网络错误不清除。OAuth 刷新只在 token 临近过期时执行；401 只撤销实际被拒且仍为当前值的 token。

## 权限与账号隔离

服务器配置只允许超级管理员修改；连接、断开和回调确认只接受认证依赖取得的当前用户，不接受目标用户 ID。个人连接测试对所有登录用户开放，共享和内置服务仅超级管理员可测。

平台身份拥有个人连接，资源身份由 MCP 按 access token 验证并决定数据权限；平台登录 token 不转发给资源服务，资源授权不改变平台角色。个人出站与执行边界拒绝已删除账号，运行中的共享与委托出站还检查登录锁定。OAuth 凭据不进入浏览器返回、模型上下文或工具元数据。

## 失败与恢复

密钥未配置或回调来源无效：核对 API/worker 密钥和固定回调后重建容器。远端拒绝或工具失败：核对 issuer、scope、回调地址、服务启停、工具开关与远端权限，纠正后重新授权或重新连接；凭据无法解密时恢复原加密密钥。

HTTP 200、工具列表和固定模型结果只证明对应层级；真实授权需浏览器和协议结果，资源隔离需工具返回及持久审计，完整问答还需真实模型、最终 result Run 和页面正文。配置存在不等于远端工具可用。

## 源码定位与验证

| 修改的语义 | Owner 与入口 |
| --- | --- |
| 配置创建、启停、内置同步、共享/个人路径选择 | [service.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/service.py)，Agent/插件使用 `resolve_runtime_mcp_tools(..., uid=...)`，严格单服务发现入口仍保留 |
| OAuth 配置、secret 分离、密钥和修订规则 | [oauth_config.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/oauth_config.py)；共享远程连接字段由 [config.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/config.py) 校验 |
| 发现、注册和 token 请求 | [oauth_protocol.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/oauth_protocol.py)；此处处理协议，不决定平台用户归属 |
| 授权发布、刷新、断开和世代核对 | [oauth_service.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/oauth_service.py)，行锁及可见性查询由 [repository.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/repository.py) 拥有 |
| 每次 HTTP 取得个人凭据与工具装配 | [oauth_runtime.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/oauth_runtime.py)；远端工具发现由 [runtime.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/runtime.py) 拥有 |
| 连接按钮、回调确认和通用授权表单 | [前端 MCP 组件](https://github.com/xerrors/Yuxi/tree/main/frontend/src/modules/extensions/ui)及 [mcpOAuth.js](https://github.com/xerrors/Yuxi/blob/main/frontend/src/modules/extensions/model/mcpOAuth.js)；[HTTP 路由](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/api/routers/extensions/mcp_oauth.py)只适配请求和认证上下文 |

持久结构由 [models.py](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/extensions/mcp/models.py) 拥有，app-init 通过[当前基线初始化器](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/migrations/main.py)为新库建立完整结构，包括个人凭证字段。正式 0.8.0 的连接归属与配置按[插件升级说明](../agents/skills-management.md#从运行依赖升级)转换。修改协议、状态或权限时，以 [真实 HTTP/PostgreSQL 测试](https://github.com/xerrors/Yuxi/blob/main/backend/test/integration/services/test_mcp_oauth.py)证明隔离、重放拒绝、刷新轮换和断开竞争；[worker E2E](https://github.com/xerrors/Yuxi/blob/main/backend/test/e2e/test_mcp_personal_oauth_e2e.py)回读最终 Run 和审计。固定模型之外，真实浏览器加实际供应商模型仍是外部接入的独立验收；完整命令与测试层级见 [测试规范](../develop-guides/testing-guidelines.md)。

# aBridge 设备接入

aBridge 随 Yuxi 默认启动。Container 和 Cube 用户都能在「个人空间 → 设备与运行环境 → 我的设备」管理个人设备；只有 Cube 的沙盒浏览器可以登记给 aBridge，由智能体控制。

## 配置、启动与访问

按[快速开始](../intro/quick-start.md)运行 `docker compose up -d`，在 `http://localhost:5173` 登录 Yuxi，在 `http://localhost:18765` 使用 aBridge。[生产部署](deployment.md)时，在环境文件里把 `YUXI_PUBLIC_URL` 和 `ABRIDGE_PUBLIC_ORIGIN` 设为浏览器可访问的 HTTPS 来源，并把 aBridge 的请求和设备 WebSocket 代理到宿主机回环端口 `18765`。

首次启动生成签名密钥、OIDC 客户端凭据、aBridge 管理员 Token 和浏览器宿主回调凭据，之后每次启动都复用；按[停机备份与恢复演练](deployment.md#停机备份与恢复演练)保留数据卷和凭据卷。升级旧部署时沿用原项目名和凭据，先[核对两个公开地址](deployment.md#_1-准备生产配置)，再用基础 Compose 文件启动。

Compose 固定使用 aBridge Server 0.5.7。设备接口在 aBridge 上，不要打到 Yuxi：`/api/platform/devices` 无凭据返回 401，返回 404 说明该版本没有设备接口；生产环境把这条请求发到 `ABRIDGE_PUBLIC_ORIGIN`。

API、Worker 和 Sandbox Runner 用 `ABRIDGE_URL` 访问 aBridge，Compose 默认 `http://abridge:8765`；浏览器跳转和委托受众用 `ABRIDGE_PUBLIC_ORIGIN`。两者只能在部署时设置，缺少任一地址时设备查询和 MCP 都不可用，「我的设备」整块不显示。身份签发必须开启，Compose 已固定 `YUXI_OIDC_PROVIDER_ENABLED=true`，自行装配的部署也要开启。管理员 Token 只供 aBridge 部署使用，Compose 不向 API 和 worker 提供有效管理员凭据。

升级前，如果曾在「实例配置」覆盖服务地址，先把该地址写入 `ABRIDGE_URL` 再重新创建容器。旧数据库里的地址和 APP 开关不再生效，APP 终端用户的浏览器登记和委托已移除。

## 授权个人设备

在「我的设备」点击「进入 aBridge」完成首次统一登录，之后按 aBridge 原有流程绑定电脑或浏览器。

平台连接默认允许访问本人全部设备和全部能力。要限制范围，在 aBridge 的连接设置里选择指定设备和能力，Yuxi 不另设授权副本；设备页和 `@` 面板读同一份授权列表。撤销平台连接后，重新登录不会恢复它，需要再次点击「进入 aBridge」重新授权。

## 智能体使用设备

「aBridge 设备」插件随部署发布；没出现在插件列表时，确认初始化成功和入口 Skill 的读取权。未配置 aBridge 地址时加载报「插件未激活：连接器 abridge 不可用」。旧库有同名 `abridge` 包时内置同步失败，API 和 worker 都不启动：备份后换标识重装、更新引用，再移除冲突标识并重新导出。

在「工具配置 → 插件」里为目标智能体选择「aBridge 设备」并保存，然后新建会话。模型先看到插件简介，调用 `load_plugin("abridge")` 后拿到设备操作说明和本人获准使用的设备工具。aBridge 不出现在直接 MCP 选择和连接器提及列表里。修改插件配置只对新建会话生效；要撤销已有会话的设备访问，在 aBridge 撤销平台连接。

OIDC ID Token 只完成登录。Yuxi 为当前有效人类用户签发最长一分钟的委托：设备列表委托的受众是公开来源下的 `/api/platform/devices`，用途 `abridge-devices-read`，权限只有 `devices:read`；智能体另用面向 `/mcp` 的 `abridge-delegation` 委托，两者不能互换。个人委托不保存到 `mcp_connections`，不进入浏览器响应或模型上下文；aBridge 复核受众、签发方、用途和本地设备策略。停用用户后不再新签发委托，已签发的最多再有效一分钟；本地浏览器会话最长十二小时。

## Cube 托管浏览器

Cube 默认模板预装 aBridge 浏览器客户端。首次登记需要本人确认授权，且 VM 能访问 aBridge 的公开地址。只需观看和接管时，直接[打开沙盒浏览器](sandbox-operations.md#打开沙盒浏览器)，无需先授权。首次授权时，尚未打开的 Chromium 会直接加载扩展启动。如果浏览器已打开，系统会断开观看并重启 Chromium，沿用同一份浏览器资料。请先保存页面中未提交的内容，授权后可重新打开画面。此后扩展会随浏览器启动，并能使用其中已登录的网站。

在「个人空间 → 设备与运行环境」找到「aBridge 浏览器授权」，没有这一项时请管理员核对[部署条件](#托管浏览器部署条件)。点击当前状态对应的入口：运行中是「授权 aBridge 操作浏览器」，休眠时是「唤醒 VM 并授权」，未创建时是「启动沙盒并授权」。你确认权限范围后页面按需启动沙盒，成功后把浏览器登记到同一身份的 aBridge 账号；取消或启动失败都不会登记设备。

已授权的 Cube 休眠后设备显示离线，授权仍然有效，智能体打开控制会话时会自动唤醒原 VM。重建环境后在「aBridge 浏览器授权」点击「重新授权」；页面显示已授权但打开会话时提示本地绑定丢失，在「运行环境 → 环境操作」选择「重新授权浏览器」；正常休眠或短暂离线无需重新授权。这两个入口只重新绑定沙盒浏览器，撤销平台连接后要在 aBridge 重新授权，只授权指定设备时也要把新设备加入范围。Yuxi 不会自动恢复被撤销的权限。

工具发现、列出设备和操作普通设备都不会唤醒 Cube。授权通过后，aBridge 只为已登记的浏览器请求宿主准备原实例，Yuxi 核对用户、公开来源、安装身份、实例代次和平台委托的 Run、执行者与租约。环境就绪后 aBridge 最多等待 15 秒确认浏览器连接，再只读复核当前授权和实例，然后建立会话；唤醒不登记新设备，也不换钥。

控制会话期间 Cube 不因空闲暂停。授权操作、结果查询和仍在执行的请求可续期，设备心跳不能续期。会话默认空闲五分钟到期，主动关闭、连接丢失或撤权也会结束会话；单次 MCP 请求超时或 Worker 退出不会关闭已建立的会话，远端操作仍可能继续。

撤权可能把操作结算为 `outcome_unknown`，不代表设备已停止；重新授权后先核对页面。会话全部结束且 Server 无待完成操作后，Cube 按普通空闲规则休眠。

### 托管浏览器部署条件

1. 按[沙盒配置与运维](sandbox-operations.md#原生执行节点)构建默认模板，配置 `SANDBOX_BACKEND=cube`。构建时自动下载并校验 aBridge 0.5.7 Linux 浏览器客户端。Runner 和浏览器模板配套发布。
2. 从 VM 验证 `ABRIDGE_PUBLIC_ORIGIN` 的 HTTPS 和 WebSocket 可达。VM 内的 `localhost` 指向 VM 自身，Cube 默认拒绝访问私网地址。隔离测试环境如需 HTTP，Yuxi 和 aBridge 都需设置 `ABRIDGE_ALLOW_INSECURE_HTTP=true`。
3. 核对 aBridge 的 `/health` 返回 `browser_host: true`。Compose 将宿主回调指向 API 的 `/api/devices/sandbox-browser/prepare`。Runner 只对本轮运行标记为需要检查的实例查询占用，服务不可用时推迟这些实例的休眠。

个人浏览器登记使用登录用户的稳定身份，由 aBridge 同一账号下的普通平台连接决定可见设备和可用能力。登记接口只接受已运行的原实例。Yuxi 核对实例身份、aBridge 只读协议和来源后，由 Runner 通过私有 stdin 将一次性票据交给来宾客户端。客户端负责扩展握手，Yuxi 最后核对来宾回执与 aBridge 已生效的设备和登记版本。只有打开控制会话时才要求设备当前在线。

## 插件配置升级

全新部署不需要登记插件，见[智能体使用设备](#智能体使用设备)。

从正式 0.8.0 升级时，标准清单只同步知识库与 DeepWiki，升级保留这两项连接的既有选择。旧部署自定义过 aBridge 连接时，先核对旧清单并审阅受影响配置；迁移会报告冲突，需要先在旧配置里移除该连接（把全选改成其余连接的显式列表），升级后再按需启用整包，设备插件的额外能力须显式启用。旧库里有同名的上传包或远程 Skill（`abridge`）时，先备份并换用另一标识重新安装、更新引用，再移除冲突标识并重新导出；留着同名非内置 Skill 会让内置同步失败，API 和 worker 不会启动。操作见 [Skill 与 MCP 升级说明](../agents/skills-management.md#从运行依赖升级)。

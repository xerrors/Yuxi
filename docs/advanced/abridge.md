# aBridge 设备接入

aBridge 随 Yuxi 默认启动。Container 和 Cube 用户都可以在「个人空间 → 设备与运行环境 → 我的设备」管理个人设备。只有 Cube 提供[沙盒浏览器](#cube-托管浏览器)。

## 配置、启动与访问

按[快速开始](../intro/quick-start.md)运行 `docker compose up -d`。开发环境默认从 `http://localhost:5173` 登录 Yuxi，访问 `http://localhost:18765` 使用 aBridge。宿主端口分别由 `YUXI_FRONTEND_PORT` 和 `YUXI_ABRIDGE_PORT` 设置。

[生产部署](deployment.md)时，在环境文件中填写两个浏览器可访问的 HTTPS 来源。将 aBridge 的请求和设备 WebSocket 代理到宿主机回环端口 `18765`。

```dotenv
YUXI_PUBLIC_URL=https://yuxi.example.com
ABRIDGE_PUBLIC_ORIGIN=https://bridge.example.com
```

Compose 首次启动时自动生成独立的 RSA 签名密钥、OIDC 客户端凭据、aBridge 管理员 Token 和浏览器宿主回调凭据，后续启动复用。按[停机备份与恢复演练](deployment.md#停机备份与恢复演练)保留数据卷、凭据卷和已有密钥。升级旧部署时沿用原项目名和凭据，先[核对两个公开地址](deployment.md#_1-准备生产配置)，再使用基础 Compose 文件启动。

当前 Compose 固定使用 aBridge Server 0.5.7。可执行 `curl -fsS http://127.0.0.1:18765/health` 检查运行版本。访问 `/api/platform/devices` 时，无凭据应返回 401，返回 404 表示版本缺少设备接口。已有 Cube 登记的部署请先阅读[升级注意事项](#升级已有登记和-cube)。

登录 Yuxi 后，在「个人空间 → 设备与运行环境」中进入 aBridge。首次统一登录自动建立普通 aBridge 用户，再按 aBridge 原有流程绑定电脑或浏览器。首次统一登录创建的平台连接默认允许访问本人全部设备及全部能力（屏幕、输入、命令、文件、浏览器）。需要限制范围时，在 aBridge 的连接设置中选择指定设备和能力；Yuxi 不另设授权副本。返回 Yuxi 刷新后，设备页只显示该平台连接获准访问的设备；Agent 使用相同用户的权限。离线和本机暂停不代表权限被解除。

API、Worker 和 Sandbox Runner 统一使用部署环境中的 `ABRIDGE_URL` 访问 aBridge，Compose 默认为 `http://abridge:8765`。浏览器跳转和委托受众使用 `ABRIDGE_PUBLIC_ORIGIN`。两者均只在部署时设置，Yuxi 页面和配置 API 无法修改。任一地址缺失时，设备查询与 MCP 均不可用。

**升级前**，如果曾在「实例配置」覆盖服务地址，请先把该地址写入部署环境的 `ABRIDGE_URL`，再重新创建相关容器。旧数据库中的地址和 APP 开关不再生效。APP 终端用户的浏览器登记和委托已移除。升级前请停止调用旧接口、排空相关任务、关闭控制会话，并在 aBridge 核对和撤销不再使用的授权。升级不会删除旧设备、凭据或虚拟机，也不会把 APP 设备转给个人。

全局用户和设备概况请进入 aBridge 查看。管理员 Token 仅供 aBridge 部署使用，Compose 显式清空 API/worker 中的同名环境值，不向它们提供有效管理员凭据，也不通过 Yuxi 页面编辑。应用初始化同步配置定义时清理历史保存的管理员 Token 覆盖值，不修改部署凭据。

登录后可在 aBridge 限制平台连接只允许部分设备，再刷新 Yuxi 设备页和 `@` 选择器，核对两处设备与智能体的 `devices_list` 一致。空授权显示空列表。服务超时、缺少接口或响应无效时，Yuxi 会提示设备服务不可用，不会查询管理台的全部设备或改用 MCP。

## 智能体使用设备

在智能体管理中打开目标智能体的“工具配置 → 插件”，选择“aBridge 设备”。模型看到插件简介，调用 `load_plugin("abridge")` 后获得设备操作说明、画面展示说明及本人获准使用的设备工具。插件中间件在后续模型请求中补充设备与沙盒的边界、异步操作等待及失败恢复约束。

aBridge 从智能体的直接 MCP 选择和会话连接器提及列表中排除。MCP 管理保留服务定义；个人设备绑定与连接授权通过「个人空间 → 设备与运行环境」维护。插件配置修改在新建会话生效，已有会话沿用[配置快照](../agents/agents-config.md)，用户的设备连接保持原状。需要撤销已有会话的设备访问时，在 aBridge 撤销平台连接。插件开发入口见[部署插件开发](../agents/plugin-development.md)。

OIDC ID Token 只完成登录。Yuxi 为当前有效人类用户签发最长一分钟的委托。设备列表委托的受众是公开来源下的 `/api/platform/devices`，用途为 `abridge-devices-read`，权限仅为 `devices:read`。智能体单独使用面向 `/mcp` 的 `abridge-delegation` 委托。两种委托无法互换。个人委托不保存到 `mcp_connections`，不进入浏览器响应或模型上下文。aBridge 复核目标受众、签发方、用途及当前本地设备策略。普通外部 MCP 的个人 OAuth 和静态凭据不受影响。

在 aBridge 撤销平台连接后，重新登录不会恢复它。用户需要显式点击“重新授权”，建立新的连接；该连接也默认允许本人全部设备及全部能力，需要按需重新收窄；旧连接及旧会话保持失效。退出 Yuxi 不会自动退出 aBridge，也不会回滚已发生的设备操作。aBridge 本地浏览器会话最长十二小时；Yuxi 停用用户后拒绝新签发，已签发委托最多继续有效一分钟。

外部身份按 issuer 与稳定用户标识映射，用户名和邮箱不参与自动合并。更换 issuer 或用户标识会产生不同身份，既有本地用户及设备不会自动迁移。aBridge 的持久数据格式由外部服务拥有；旧运行数据不能仅凭 Yuxi 配置更新就认定兼容。需要保留历史设备时，应先做在线备份并在停机维护窗口显式转换、验证，不能把开发副本的调整当作生产升级。本接入不操作现有部署的数据。

## Cube 托管浏览器

Cube 默认模板预装 aBridge 浏览器客户端。首次登记需要本人确认授权，且 VM 能访问 aBridge 的公开地址。只需观看和接管时，直接[打开沙盒浏览器](sandbox-operations.md#打开沙盒浏览器)，无需先授权。首次授权时，客户端在当前 Chromium 中加载预装扩展，无需重启浏览器。此后扩展会随浏览器启动，并能使用其中已登录的网站。

在「个人空间 → 设备与运行环境」找到「aBridge 浏览器授权」。若没有这一项，请管理员核对下方[部署条件](#托管浏览器部署条件)。运行中显示「授权 aBridge 操作浏览器」，休眠时显示「唤醒 VM 并授权」，尚未创建时显示「启动沙盒并授权」。点击后页面会复查环境状态。阅读权限范围并在 Yuxi 确认后，页面按需先启动沙盒，成功后再将浏览器登记到同一身份的 aBridge 账号。取消或启动失败都不会登记设备。也可以单独启动沙盒，稍后再授权。如果上次唤醒超时，页面可能显示「确认运行状态」，点击后会重新核对原 VM。

「aBridge 浏览器授权」显示授权状态。已授权的 Cube 休眠后，浏览器仍然可用，智能体打开控制会话时会自动唤醒原 VM。要查看设备是否在线，请在同页「我的设备」点击「刷新设备」。

- 重建环境后，在「aBridge 浏览器授权」点击「重新授权」。
- 如果页面显示已授权，但打开会话时提示本地绑定丢失，在「运行环境 → 环境操作」选择「重新授权浏览器」。正常休眠或短暂离线无需重新授权。
- 如果设备已暂停或授权已撤销，先在 aBridge 核对设备和授权。Yuxi 不会自动恢复被撤销的权限。

工具发现、列出设备和操作普通设备都不会唤醒 Cube。aBridge 在授权通过后，仅为已登记的浏览器请求宿主准备原实例。aBridge 通过受信回调提供设备登记和在线状态。Yuxi 核对用户、公开来源、安装身份和实例代次，冷恢复时再核对来宾的设备及登记版本。平台委托还要核对 Run、执行者和租约。使用个人 API Key 的运行也会复核该 Key。已授权的直连客户端也能打开个人浏览器。唤醒不会登记新设备或换钥。环境就绪后，aBridge 最多等待 15 秒确认浏览器连接，随后向 Yuxi 只读复核当前授权和实例，再建立会话。连接已丢失的旧会话需要重新打开并观察页面。

控制会话期间，即使智能体在思考或等待用户回复，Cube 也不会因空闲暂停。授权操作、结果查询和仍在执行的请求可续期，设备心跳不续期。会话默认空闲五分钟到期，主动关闭、设备连接丢失或撤权也会结束会话。单次 MCP 请求超时或 Worker 退出不会关闭已建立的控制会话，远端操作仍可能继续执行。如果 Server 等待浏览器回执超时，即使已关闭会话，也会保留占用，直到原连接收到终态回执或断开。迟到的回执不会改写已返回的未知结果。最后一个会话结束且 Server 没有待完成操作后，Cube 按普通空闲规则休眠。撤权时 Server 可能将操作结算为 `outcome_unknown`，这不能证明设备已停止执行，重新授权后应先核对页面。详见[沙盒生命周期](../mechanisms/sandbox.md#生命周期与并发)。

如果你在 aBridge 只授权了指定设备，请在那里把新设备加入授权范围。撤销过平台授权的账号，需要在 aBridge 显式重新授权。

如果创建环境失败，请管理员核对 Cube 节点空间和模板。故障排除后，在运行环境的“环境操作”菜单中选择“重建环境”，核对清除范围后确认。

### 托管浏览器部署条件

1. 按[沙盒配置与运维](sandbox-operations.md#原生执行节点)构建默认模板，配置 `SANDBOX_BACKEND=cube`。构建时自动下载并校验 aBridge 0.5.7 Linux 浏览器客户端。模板只影响新建 VM，已有 VM 可按下文[单独升级客户端](#升级已有登记和-cube)。
2. 从 VM 验证 `ABRIDGE_PUBLIC_ORIGIN` 的 HTTPS 和 WebSocket 可达。VM 内的 `localhost` 指向 VM 自身，Cube 默认拒绝访问私网地址。隔离测试环境如需 HTTP，Yuxi 和 aBridge 都需设置 `ABRIDGE_ALLOW_INSECURE_HTTP=true`。
3. 核对 aBridge 的 `/health` 返回 `browser_host: true`。Compose 将宿主回调指向 API 的 `/api/devices/sandbox-browser/prepare`。Runner 只对本轮运行标记为需要检查的实例查询占用，服务不可用时推迟这些实例的休眠。

个人浏览器登记使用登录用户的稳定身份，由 aBridge 同一账号下的普通平台连接决定可见设备和可用能力。登记接口只接受已运行的原实例。Yuxi 核对实例身份、aBridge 只读协议和来源后，由 Runner 通过私有 stdin 将一次性票据交给来宾客户端。客户端负责扩展握手，Yuxi 最后核对来宾回执与 aBridge 已生效的设备和登记版本。只有打开控制会话时才要求设备当前在线。

### 升级已有登记和 Cube

请同步更新 Web、API 和 Worker。旧版页面的重连入口已移除，新版 Worker 签发个人委托时不再发送空的 APP 标识。

在维护窗口暂停接收新任务，排空任务并关闭控制会话。先在备份副本上验证目标 Server 能读取原有登记和设备凭据。保留 PostgreSQL 和 aBridge 数据卷，同时切换配套的 Server、API、Worker 和 Sandbox Runner。新版 Server 停止向浏览器发送会话占用，新版客户端的 `status` 不再返回 `active`，旧 Runner 会误判或无法确认空闲。不要混用两套休眠机制。

旧 VM 继续使用原客户端。要让 Viewer 与扩展共用浏览器，需要[更新模板并重建 VM](sandbox-operations.md#打开沙盒浏览器)，单独升级客户端无法切换浏览器运行方式。新版 Runner 不进入 VM 查询占用。放流前确认 Server 的 `/health` 返回 `browser_host: true`，用原设备打开控制会话，跨过空闲阈值后确认 VM 仍在运行，关闭后检查后续巡检能正常暂停。

仅需安装或更新客户端时，将 `scripts/abridge/upgrade-managed-browser.py` 和 `docker/cube/check_abridge_client.py` 复制到 VM 内同一管理员目录。先停止浏览器专用账号的进程，再通过可信来宾管理通道以 root 执行，传入受信发行物的 SHA-256。普通模板需要能下载固定 Playwright 版本对应的 Chromium。

```bash
/usr/local/bin/python3 -I upgrade-managed-browser.py "/path/to/abridge-client-browser-${BROWSER_VERSION}-linux.tar.gz" \
  --sha256 "$BROWSER_RELEASE_SHA256"
```

工具需要能在同一文件系统内重命名安装目录。部分 OverlayFS 环境不允许直接重命名来自镜像只读层的目录，遇到这种情况请通过镜像构建更新客户端。每次更新都将原安装保存在 `/opt/yuxi-managed-browser.before-upgrade-<UTC 时间戳>`。重复安装同一发行物不会新增备份。验收后可按回退需要清理旧副本。不再接受 `--public-origin`，也不迁移旧试用版的 Profile。当前客户端的绑定与资料仍由专用账号管理。

回退时先停流并关闭控制会话，在同一维护窗口恢复原 Server、API、Worker、Runner 和模板配置。若更新过来宾客户端，先停止专用账号的进程，再恢复原安装。若发生过换绑或换钥，需配套恢复已备份的 aBridge 数据和该账号的绑定及浏览器资料，核对原设备 ID 和连接状态后再放流。

## 插件配置升级

正式 0.8.0 的标准清单只提供知识库与 DeepWiki。升级保留这两项连接的既有选择。若部署自行登记了 aBridge，先核对旧清单并审阅受影响配置，设备插件的额外能力须显式启用。操作见 [Skill 与 MCP 升级说明](../agents/skills-management.md#从运行依赖升级)。

## 协议验证

先在隔离 Compose 项目中用空卷启动 aBridge，再用现有 schema 6 数据卷的备份副本验证升级。通过 `/health` 核对运行版本，并从 aBridge 设备列表核对已有登记。Cube 需要单独验证浏览器登记和在线状态，容器健康检查只覆盖 Server 启动。

在配置了 aBridge 的隔离环境中，使用已在 aBridge 完成平台授权的专用测试超级管理员账号验证插件链路。该用例通过真实 API 与 Worker 运行只读设备列表工具，并回读两轮会话的持久结果。

```bash
docker compose exec -e E2E_USERNAME -e E2E_PASSWORD api \
  uv run --no-sync --group test pytest test/e2e/test_abridge_plugin_e2e.py
```

测试账号与执行前提见[测试规范](../develop-guides/testing-guidelines.md#常用命令)。未配置 aBridge，或设备预检返回需要登录时，该探针会跳过。

# aBridge 设备接入

本页供部署管理员启用 aBridge 统一登录和个人设备访问。需要 Yuxi、Docker Compose，以及浏览器可达的两个公开来源。未启用集成时，Yuxi 的普通聊天与 aBridge 本地账户继续独立工作。

## 配置、启动与访问

先按[部署指南](deployment.md)准备 Yuxi 环境文件。生产部署将下面的 `.env` 换成 `.env.prod` 或实际使用的环境文件。生成集成配置：

```bash
uv run --project backend python scripts/init_abridge.py \
  --env-file .env \
  --yuxi-url https://yuxi.example.com \
  --abridge-origin https://bridge.example.com
```

初始化器生成独立 RSA 签名密钥、OIDC 客户端凭据和 aBridge 管理员 Token，保存到环境文件和旁边的私有 `.yuxi-identity/` 目录。重复运行保留已有凭据。目录为私有访问，密钥以 `0640` 供文件所属组只读；Compose 将该组补充给固定 UID 的 API/worker，避免宿主用户 UID 不同时无法读取。环境文件及密钥需要备份，不能提交到仓库；aBridge 仅取得公开密钥，不取得 Yuxi 登录签名密钥或 Provider 私钥。

升级前备份 aBridge 数据卷，核对实际镜像和数据库。使用 Cube 托管浏览器时，请先阅读[升级已有登记和 Cube](#升级已有登记和-cube)。

```bash
docker compose -f docker-compose.yml -f docker-compose.abridge.yml up -d --wait
```

生产环境将基础文件改为 `docker-compose.prod.yml`，并使用对应 `--env-file`。可选 aBridge 文件不替代基础拓扑。[Compose](https://github.com/xerrors/Yuxi/blob/main/docker-compose.abridge.yml) 固定官方 aBridge 0.5.5 多架构镜像摘要，沿用镜像的 Server 启动入口，将状态存入独立命名卷，并默认只在回环地址发布端口 `18765`。反向代理需要将 aBridge 的公开来源转发到该端口，并支持设备 WebSocket。调整宿主端口使用 `YUXI_ABRIDGE_PORT`。默认端口可用 `curl -fsS http://127.0.0.1:18765/health` 核对运行版本。

公开来源是浏览器和设备使用的地址。生产 Yuxi 的 OIDC 回调使用 HTTPS。初始化器只接受回环地址上的 HTTP 来源。隔离部署已配置 HTTP 来源时，需在 Yuxi 与 aBridge 显式设置 `ABRIDGE_ALLOW_INSECURE_HTTP=true`。aBridge 的 OIDC backchannel 在 Compose 中映射到 `http://api:5050`，只改变服务器请求的传输地址，issuer、浏览器跳转和令牌受众仍使用公开来源。使用浏览器可以访问的公开地址。

登录 Yuxi 后，在「个人空间 → 设备与运行环境」中进入 aBridge。首次统一登录自动建立普通 aBridge 用户，再按 aBridge 原有流程绑定电脑或浏览器。首次统一登录创建的平台连接默认允许访问本人全部设备及全部能力（屏幕、输入、命令、文件、浏览器）。需要限制范围时，在 aBridge 的连接设置中选择指定设备和能力；Yuxi 不另设授权副本。返回 Yuxi 刷新后，设备页只显示该平台连接获准访问的设备；Agent 使用相同用户的权限。离线和本机暂停不代表权限被解除。

超级管理员可展开「实例配置」编辑后端通信的服务 URL。全局用户和设备概况请进入 aBridge 查看。公开来源由部署配置 `ABRIDGE_PUBLIC_ORIGIN` 固定，缺失时设备入口与 MCP 均不可用，不回退到内部地址。管理员 Token 仅供 aBridge 部署使用，Compose 显式清空 API/worker 中的同名环境值，不向它们提供有效管理员凭据，也不通过 Yuxi 页面编辑。应用初始化同步配置定义时清理历史保存的管理员 Token 覆盖值，不修改部署凭据。

使用自建镜像时，先构建镜像，再通过 `ABRIDGE_IMAGE` 指定镜像引用。

## 智能体使用设备

在智能体管理中打开目标智能体的“工具配置 → 插件”，选择“aBridge 设备”。模型看到插件简介，调用 `load_plugin("abridge")` 后获得设备操作说明、画面展示说明及本人获准使用的设备工具。插件中间件在后续模型请求中补充设备与沙盒的边界、异步操作等待及失败恢复约束。

aBridge 从智能体的直接 MCP 选择和会话连接器提及列表中排除。MCP 管理保留服务定义；个人设备绑定与连接授权通过「个人空间 → 设备与运行环境」维护。插件配置修改在新建会话生效，已有会话沿用[配置快照](../agents/agents-config.md)，用户的设备连接保持原状。需要撤销已有会话的设备访问时，在 aBridge 撤销平台连接。插件开发入口见[部署插件开发](../agents/plugin-development.md)。

集成使用两种不同凭据：OIDC ID Token 只完成登录；Yuxi 在每次 MCP 出站前为当前有效人类用户签发最长一分钟的专用委托。个人委托不保存到 `mcp_connections`，不进入浏览器响应或模型上下文。aBridge 复核目标受众、签发方、用途及当前本地设备策略。普通外部 MCP 的个人 OAuth 和静态凭据不受影响。

在 aBridge 撤销平台连接后，重新登录不会恢复它。用户需要显式点击“重新授权”，建立新的连接；该连接也默认允许本人全部设备及全部能力，需要按需重新收窄；旧连接及旧会话保持失效。退出 Yuxi 不会自动退出 aBridge，也不会回滚已发生的设备操作。aBridge 本地浏览器会话最长十二小时；Yuxi 停用用户后拒绝新签发，已签发委托最多继续有效一分钟。

外部身份按 issuer 与稳定用户标识映射，用户名和邮箱不参与自动合并。更换 issuer 或用户标识会产生不同身份，既有本地用户及设备不会自动迁移。aBridge 的持久数据格式由外部服务拥有；旧运行数据不能仅凭 Yuxi 配置更新就认定兼容。需要保留历史设备时，应先做在线备份并在停机维护窗口显式转换、验证，不能把开发副本的调整当作生产升级。本接入不操作现有部署的数据。

## Cube 托管浏览器

个人和外部 APP 首次登记都需要管理员先启用托管浏览器，并配置支持宿主回调的 aBridge Server、宿主凭据和 Cube 模板。具体步骤见下方[部署条件](#托管浏览器部署条件)。

在「个人空间 → 设备与运行环境」的运行环境区点击「连接沙盒浏览器」。首次连接会准备本人的 Cube，并把其中的浏览器登记到本人的 aBridge 账号。在同页的「我的设备」点击「刷新设备」即可在当前授权范围内看到它。启用了 aBridge 插件的智能体通过同一个设备列表使用浏览器。Cube 休眠后，列表里的设备可能显示离线。指定已登记的沙盒浏览器时，智能体打开浏览器控制会话会自动唤醒原 VM。也可以在运行环境点击「重新连接」手动唤醒。在 aBridge 重新生成设备凭据后，也从这里连接原来的浏览器。

工具发现、列出设备和操作普通设备都不会唤醒 Cube。aBridge 在授权通过后，仅为已登记的浏览器请求宿主准备原实例。aBridge 通过受信回调提供设备登记和在线状态。Yuxi 核对用户、公开来源、安装身份和实例代次，冷恢复时再核对来宾的设备及登记版本。平台委托还要核对 Run、执行者和租约，APP 委托仍受当前 APP 和 Key 限制。已授权的直连客户端也能打开个人浏览器。唤醒不会登记新设备或换钥。环境就绪后，aBridge 最多等待 15 秒确认浏览器连接，随后向 Yuxi 只读复核当前授权和实例，再建立会话。连接已丢失的旧会话需要重新打开并观察页面。

控制会话期间，即使智能体在思考或等待用户回复，Cube 也不会因空闲暂停。授权操作、结果查询和仍在执行的请求可续期，设备心跳不续期。会话默认空闲五分钟到期，主动关闭、设备连接丢失或撤权也会结束会话。单次 MCP 请求超时或 Worker 退出不会关闭已建立的控制会话，远端操作仍可能继续执行。如果 Server 等待浏览器回执超时，即使已关闭会话，也会保留占用，直到原连接收到终态回执或断开。迟到的回执不会改写已返回的未知结果。最后一个会话结束且 Server 没有待完成操作后，Cube 按普通空闲规则休眠。撤权时 Server 可能将操作结算为 `outcome_unknown`，这不能证明设备已停止执行，重新授权后应先核对页面。详见[沙盒生命周期](../mechanisms/sandbox.md#生命周期与并发)。

如果你在 aBridge 只授权了指定设备，请在那里把新设备加入授权范围。撤销过平台授权的账号，需要在 aBridge 显式重新授权。

如果创建环境失败，请管理员核对 Cube 节点空间和模板。故障排除后，在运行环境的“环境操作”菜单中选择“重建环境”，核对清除范围后确认。

外部 APP 通过 [Agents Public API](agents-public-api.md#启动托管浏览器)启动所属终端用户的浏览器。

### 托管浏览器部署条件

1. 普通设备可使用默认镜像。托管浏览器需使用支持宿主回调和 `POST /api/browser-host/activity` 的 aBridge Server。将 `ABRIDGE_IMAGE` 设为该镜像，在环境文件里设置 `ABRIDGE_MANAGED_BROWSER_ENABLED=true`，再执行上文的初始化命令。初始化器会生成独立的 `ABRIDGE_BROWSER_HOST_TOKEN`。重复运行会保留原值。

   Compose 将宿主回调指向 API 的 `/api/devices/sandbox-browser/prepare`。API、Runner 和 Server 需要同一宿主凭据。Runner 只对本轮运行标记为需要检查的实例通过 `ABRIDGE_URL` 查询占用。服务不可用时这些实例推迟休眠，普通实例不受影响。实例配置中的服务地址如有覆盖，需与该地址一致。仅在受信网络中使用 HTTP，跨主机部署请使用 HTTPS。核对 Server 的 `/health` 返回 `browser_host: true`，再开放流量。旧镜像、凭据不匹配或占用查询不可用时，巡检会保留待检查的 VM，修复后下一轮自动重试。
2. 新建模板时，获取上述版本的 `abridge-client-browser` 发行物，按受信的 SHA-256 校验后解包。在 Cube 节点用解包目录作为镜像构建上下文。模板基础镜像需带与发行物相同版本的 Playwright 和 Chromium。Cube 使用 Python 3.13，发行包中仅供 Python 3.11 以下版本使用的 `tomli` 无需安装。

   ```bash
   docker build -f docker/cube/Dockerfile.managed-browser \
     --build-arg CUBE_USER_IMAGE=127.0.0.1:5000/yuxi-user:0.1 \
     --build-context abridge-browser-client=/path/to/abridge-client-browser \
     -t yuxi-user-managed-browser:local docker/cube
   ```

   用 [Cube 节点](sandbox-operations.md#原生执行节点)的本地镜像仓库登记新版模板。

   ```bash
   docker tag yuxi-user-managed-browser:local 127.0.0.1:5000/yuxi-user-managed-browser:local
   docker push 127.0.0.1:5000/yuxi-user-managed-browser:local
   cubemastercli template create-from-image \
     --image http://127.0.0.1:5000/yuxi-user-managed-browser:local \
     --alias yuxi-user-managed-browser --cpu 1000 --memory 2048 \
     --writable-layer-size 2G --expose-port 49983 --probe 49983 --probe-path /health
   ```

   按[沙盒配置与运维](sandbox-operations.md#原生执行节点)为 Sandbox Runner 配置 Cube 节点，设置 `SANDBOX_BACKEND=cube`，并将 `CUBE_TEMPLATE_ID` 设为新模板别名。新模板只用于新建 VM。浏览器 Profile 属于当前 VM 的专用账户，暂停恢复或重启会沿用它。
3. 从 Cube 验证 `ABRIDGE_PUBLIC_ORIGIN` 的 HTTPS 和 WebSocket 可达。aBridge 客户端使用该地址兑换票据和建立浏览器连接。Cube 默认拒绝访问私网地址。API 和 Worker 从已配置的内部服务 URL 调用登记和 MCP。隔离测试环境如需使用 HTTP，Yuxi 和 aBridge 都需设置 `ABRIDGE_ALLOW_INSECURE_HTTP=true`。
4. APP 接入由超级管理员在「个人空间 → 设备与运行环境 → 实例配置」启用 `allow_shadow_managed_browser`。个人浏览器登记使用登录用户的稳定身份，由 aBridge 同一账号下的普通平台连接决定可见设备和可用能力。Yuxi 准备 VM 前检查 aBridge 只读协议和来源，准备后由 Runner 通过私有 stdin 将一次性票据交给来宾客户端。就绪要求扩展已经连通，且 aBridge 确认同一设备和登记版本在线。

关闭开关后，Yuxi 拒绝新的 APP 登记和委托。已经签发的委托最长一分钟到期，设备仍按 aBridge 的登记与授权运行。要立即作废该设备的密钥、一次性票据及受限连接，请在 aBridge 撤权。

### 升级已有登记和 Cube

在维护窗口暂停接收新任务，排空任务并关闭控制会话。先在备份副本上验证目标 Server 能读取原有登记和设备凭据。保留 PostgreSQL 和 aBridge 数据卷，同时切换配套的 Server、API、Worker 和 Sandbox Runner。新版 Server 停止向浏览器发送会话占用，新版客户端的 `status` 不再返回 `active`，旧 Runner 会误判或无法确认空闲。不要混用两套休眠机制。

已有登记、浏览器资料和能正常启动的客户端无需改动。新版 Runner 不进入 VM 查询占用。关闭新登记时保留宿主凭据，已有个人设备仍受原授权和休眠检查保护。放流前确认 Server 的 `/health` 返回 `browser_host: true`，用原设备打开控制会话，跨过空闲阈值后确认 VM 仍在运行，关闭后检查后续巡检能正常暂停。

仅需安装或更新客户端时，将 `scripts/abridge/upgrade-managed-browser.py` 和 `docker/cube/check_abridge_client.py` 复制到 VM 内同一管理员目录。先停止浏览器专用账号的进程，再通过可信来宾管理通道以 root 执行，传入受信发行物的 SHA-256。普通模板需要能下载固定 Playwright 版本对应的 Chromium。

```bash
/usr/local/bin/python3 -I upgrade-managed-browser.py "/path/to/abridge-client-browser-${BROWSER_VERSION}-linux.tar.gz" \
  --sha256 "$BROWSER_RELEASE_SHA256"
```

工具需要能在同一文件系统内重命名安装目录。部分 OverlayFS 环境不允许直接重命名来自镜像只读层的目录，遇到这种情况请通过镜像构建更新客户端。每次更新都将原安装保存在 `/opt/yuxi-managed-browser.before-upgrade-<UTC 时间戳>`。重复安装同一发行物不会新增备份。验收后可按回退需要清理旧副本。不再接受 `--public-origin`，也不迁移旧试用版的 Profile。当前客户端的绑定与资料仍由专用账号管理。

回退时先停流并关闭控制会话，在同一维护窗口恢复原 Server、API、Worker、Runner 和模板配置。若更新过来宾客户端，先停止专用账号的进程，再恢复原安装。若发生过换绑或换钥，需配套恢复已备份的 aBridge 数据和该账号的绑定及浏览器资料，核对原设备 ID 和连接状态后再放流。

### 恢复 APP 终端运行环境

`sandbox_create_failed` 表示 Cube 未能完成创建。`sandbox_unavailable` 表示已有失败记录，需要部署管理员检查。先恢复节点资源，再在「系统管理 → 用户管理」筛选 APP 终端用户，核对 APP、终端标识和完整 UID。重建会清理来宾主目录中的文件与软件，工作区和技能保留。确认目标、清除范围和无在途任务后，在 Yuxi 部署目录运行以下命令。成功推进到新代次后，针对旧代次的恢复请求会被拒绝。

```bash
docker compose exec -T api uv run --no-sync python - '<终端 UID>' <<'PY'
import asyncio
import sys

from yuxi.infrastructure.postgres.manager import pg_manager
from yuxi.infrastructure.postgres.models import load_models
from yuxi.modules.identity.repositories.users import UserRepository
from yuxi.modules.sandbox.client import SandboxClient

async def recover(uid):
    load_models()
    pg_manager.initialize()
    try:
        user = await UserRepository().get_by_uid(uid)
        if user is None or user.is_deleted or user.user_kind != "end_user":
            raise SystemExit("请核对当前部署的 APP 终端 UID")
        sandbox = SandboxClient()
        status = await sandbox.status(uid)
        rebuild = status["actions"].get("rebuild")
        if status["state"] != "failed" or not rebuild or not rebuild["enabled"]:
            raise SystemExit("当前环境未处于可重建的故障状态")
        result = await sandbox.rebuild(uid, rebuild_token=rebuild["token"])
        print(result["state"], result["generation"])
    finally:
        await pg_manager.close()

asyncio.run(recover(sys.argv[1]))
PY
```

环境恢复后，APP 使用原 APP Key 和终端标识重新调用托管浏览器接口。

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

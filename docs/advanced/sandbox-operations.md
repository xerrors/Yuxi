# 沙盒配置与运维

本页供选择 Cube 用户 VM 的管理员准备执行节点。默认部署使用 [Container 沙盒](container-sandbox.md)。CubeSandbox v0.9.0 需要专用的 Linux/KVM 节点。执行节点与应用主机必须能读写同一份 Workspace，读取同一份 Skills 投影。

应用服务中只有 `sandbox-runner` 连接 Cube。它通过 CubeAPI 管理实例，通过 CubeProxy 访问来宾 envd。管理密钥只发给 CubeAPI。API 和 Worker 使用同一套 [Runner 认证](deployment.md#沙盒数据库与密钥)。

## 原生执行节点

在全新的 x86_64 专用 Linux 节点确认 `/dev/kvm` 可用。在仓库根目录运行以下命令，调用 [CubeSandbox v0.9.0 官方安装器](https://github.com/TencentCloud/CubeSandbox/releases/tag/v0.9.0)。仅在执行节点安装，避免在应用容器或用户 VM 中执行。

```bash
sudo bash docker/cube/setup-node.sh
```

脚本使用官方发行包自带的来宾内核和节点配额，安装后检查本机控制面的 `/health`。默认使用国内镜像，使用上游默认镜像源时执行 `sudo env MIRROR= bash docker/cube/setup-node.sh`。脚本不升级其他版本的节点。安装失败时，管理员可在节点上查看 `/opt/yuxi-cube/install.log`，不要公开安装日志和角色凭据。

在启用 SELinux 的 OpenCloudOS 节点上，若 Cubestor 无法挂载 JuiceFS，或 CubeProxy 无法读取证书，先核对审计日志中的拒绝记录。检查容器挂载的共享目录、缓存、代理证书和日志目录的安全标签。仅修正确认被拒绝的挂载点并重启对应服务，保持 SELinux 强制模式。安装完成后还要验证模板发布、创建实例和执行命令，单独的控制面健康检查无法覆盖这些路径。

将 `docker/cube/Dockerfile.user`、`docker/cube/browser_*.py`、`docker/cube/check_abridge_client.py` 和 `docker/cube/build-template.sh` 复制到 `/opt/yuxi-cube/`，运行 `sudo bash /opt/yuxi-cube/build-template.sh` 注册 `yuxi-user` 模板。模板的普通账号 UID/GID 默认为 1000，与应用文件身份一致，禁用 sudo。

### 连接应用

在应用主机的 `.env` 或 `.env.prod` 选择 Cube。控制面与应用同机且使用默认端口时，只需选择后端。独立节点将地址改为 Runner 可达的私网地址。控制面启用认证时，填写对应密钥。

```dotenv
SANDBOX_BACKEND=cube
CUBE_ENDPOINT=http://host.docker.internal:3000
CUBE_API_KEY=
```

默认从控制面地址取得代理主机名，代理端口为 80。仅在节点布局不同或需要自定义模板时覆盖相应变量。升级时请将原有的 `CUBE_API_URL` 改名为 `CUBE_ENDPOINT`，旧变量不再读取。

| 变量 | Compose 默认值 |
|---|---|
| `CUBE_PROXY_NODE_IP` | 控制面主机名或 IP |
| `CUBE_PROXY_PORT_HTTP` | `80` |
| `CUBE_TEMPLATE_ID` | `yuxi-user` |
| `CUBE_NODE_USER_DATA_DIR` | `/data/shared/yuxi/threads` |
| `CUBE_NODE_SKILL_PROJECTION_DIR` | `/data/shared/yuxi/skill-projections` |
| `SANDBOX_IDLE_SECONDS` | `300` |

两个 `CUBE_NODE_*` 值都是执行节点上的目录，分别与 API/worker 的 `/app/user-data`、`/app/skill-projections` 指向同一份底层文件；容器路径不能直接当成节点路径。示例要求管理员先将这两份存储共享或绑定到执行节点的 `/data/shared/yuxi` 下，符合 CubeMaster 默认的 `/data/shared/` 挂载白名单；设置环境变量不会创建共享挂载。使用其他节点目录时，管理员在 `extra_conf.allowed_host_mount_prefixes` 中显式配置所需窄前缀。

每个用户 VM 只挂载其 Workspace 子目录和授权 Skills 投影，投影只读；平台来源目录、数据库目录、`.env` 和 Docker socket 均不挂载。控制面及数据代理通过私网供 Runner 访问，不作为公网产品接口开放。VM 默认禁止私网出口，外网包安装可用。

同一用户的不同 Run 复用同一 VM，协作树成员共用 Project Workdir；运行数受当前协作树并发配置约束。模板构建脚本默认使用 `--cpu 1000 --memory 1024`。节点容量需要按活跃用户与命令负载测量，执行上限与应用连接池预算见[Agent 并发容量](./agent-concurrency-capacity.md)。

开发环境按[快速开始](../intro/quick-start.md)启动应用，生产环境按[部署指南](deployment.md)操作。更新镜像或内置定义时按[共享内容更新](deployment.md#共享内容更新与失败重试)恢复服务。

Runner 启动时检查控制面、模板及代理。按[运维与验证](#运维与验证)确认实例和挂载可用。不要把管理密钥放入[用户环境变量](configuration.md#用户-agent-环境变量)或 Skill。

### 模板工具

默认开发工具链为 Node 24、npm/npx、Python 3.13.15、pip、venv、uv/uvx 0.12.6 和 Git。`python`、`python3`、`pip`、`pip3` 指向模板提供的 Python 3.13；Ubuntu 的 `/usr/bin/python3` 保留供系统和内部文件操作使用。项目优先通过 `uv venv` 和 `uv pip install --python .venv/bin/python <package>` 安装依赖，其他 Python 版本由 uv 在用户 Home 中按需管理。

模板构建时自动下载并校验 [aBridge 浏览器客户端](abridge.md#托管浏览器部署条件)。客户端和 Viewer 共用专用账号下的同一个 Chromium 实例，与普通命令执行账号隔离。

模板预装 `curl wget jq ripgrep file zip unzip`、Noto CJK 和 Poppler PDF 工具。默认 Python 提供固定版本的 Playwright、httpx、BeautifulSoup、Pillow、openpyxl、PyMySQL；uv 新建的独立虚拟环境仍按项目声明依赖。Playwright 配套的 Chromium 和系统库在模板构建时安装，普通用户的 `/home/user/.cache/ms-playwright` 链接到只读的 `/opt/yuxi-browser/chromium`，普通账号可直接通过 `python -m playwright` 或 `playwright` 使用。普通用户的 Playwright 默认以无头模式运行。包和浏览器需配套升级。

Skills 页的推荐区提供“浏览器与网页自动化”分组，可按需安装 Vercel [agent-browser](https://github.com/vercel-labs/agent-browser) 或 Microsoft [playwright-cli](https://github.com/microsoft/playwright-cli) 官方 Skill。Skill 提供操作指南，所需 CLI 和浏览器依赖按上游指南安装在用户 VM；预装的 Python Playwright 不提供这两个 CLI。

浏览器 profile、session 与登录状态的复用由所选 CLI 的实际配置管理，系统提示词只负责选择浏览器 Skill。agent-browser 跨浏览器重启保存状态需要显式配置持久 profile 或状态恢复，详见[上游会话文档](https://agent-browser.dev/sessions)。不同用户有各自的 VM Home；显式重建既有 VM 前需按下文确认 Home 数据保留，因为重建可能清除浏览器配置。

## 打开沙盒浏览器

在个人空间「设备与运行环境」点击「打开浏览器」，也可以从聊天侧栏选择「浏览器」。登录后可直接访问 `/browser`。首次使用时点击「连接浏览器」，系统会启动或唤醒个人 Cube，并打开专用账号下的 Chromium。无需创建对话或授权 aBridge。授权后，aBridge 打开的任务标签页会在此窗口显示，双方共用网站登录状态。关闭观看窗口只断开画面和输入，手动接管不会暂停 aBridge。

打开或重新连接时默认仅观看。点击「操作浏览器」会重新连接并启用键盘和鼠标。点击「停止操作」会立即停止输入并重新以只读方式连接。切换时画面会短暂中断，浏览器和当前页面保持打开。

操作时连续 90 秒没有键鼠输入，沙盒会释放按下的键和鼠标按钮并断开观看。页面保持断开，点击「重新连接」后恢复只读观看。画面刷新、心跳和 aBridge 操作不会重置计时。仅观看时没有这项超时限制。

同一浏览器只保留一个观看窗口。新窗口完成画面握手后，原窗口才会断开。关闭观看窗口不会关闭 Chromium。

使用自定义反向代理时，为 `/api/user/sandbox/browser/view` 启用 WebSocket 升级，并在 `YUXI_PUBLIC_URL` 或 `YUXI_CORS_ORIGINS` 中明确配置页面来源。Runner 经 CubeProxy 访问沙盒私有端口 `6081`，无需向公网开放此端口。请配套发布前端、API、Runner 和 Cube 模板。

## 升级已有部署

按[停机与数据库升级步骤](deployment.md#_3-数据库与文件目录)让旧 Runner 排空命令并确认清理。若旧服务名为 `sandbox-runner-cube`，停机后在旧版目录沿用原 Compose 配置，执行 `docker compose --profile cube rm -sf sandbox-runner-cube`。新旧 Runner 不能同时接手命令。

重新构建并发布模板只影响新建 VM。已有 VM 缺少 Skills CLI 时，管理员可单独更新程序。旧 VM 的浏览器来宾程序没有新的观看握手和授权命令，观看与授权都会失败，需要重建 VM 才能继续使用浏览器。

### 个人 Skill 标准目录

Cube 模板和 Container 镜像均预装 `skills@1.11.0`。扩展页直接调用 `/usr/local/bin/skills`，使用独立的临时 HOME，不加载用户登录脚本和个人环境变量。若远程来源需要代理，应在执行环境提供相应的网络连通性。个人对话中仍可自行运行 `npx`。

模板提供 `~/.agents/skills → /home/user/workspace/agents/skills`，CLI 的全局安装直接进入持久 Workspace。安装命令与发现规则见[管理 Skills](../agents/skills-management.md#安装方式)。

已有 VM 缺少入口时，以普通用户执行以下命令即可补建。

```bash
mkdir -p /home/user/workspace/agents/skills /home/user/.agents
ln -sT /home/user/workspace/agents/skills /home/user/.agents/skills
```

若入口已存在，`ln` 明确失败且保留原内容；用 `readlink /home/user/.agents/skills` 核对目标。若是已有真实目录，先备份并核对其中技能与 Workspace 的同名内容，再由用户显式整理，不能强制覆盖或删除。

## 当前机器的嵌套开发节点

`docker/cube/compose.yml` 与 `run-vm.sh` 仅帮助在当前机器开发验证。准备私有 `node.env`，内容包括 `CUBE_GUEST_BOOTSTRAP_PASSWORD`、`CUBE_DATA_DIR`、`CUBE_SHARED_DIR`、`CUBE_GATEWAY_IP`、`CUBE_KVM_GID`。`CUBE_GATEWAY_IP` 是发布 Cube 控制面和代理端口的宿主机 Docker bridge 地址（常见为 `docker0` 的 `172.17.0.1`，可用 `ip -4 addr show docker0` 查看）；`CUBE_KVM_GID` 是 `/dev/kvm` 的组 ID（`stat -c %g /dev/kvm`）。共享目录应为 Yuxi state 下的 `yuxi`，其中包含 `threads` 和 `skill-projections`。文件与 Home 实例不是节点 qcow2 的迁移包。

```bash
docker compose --env-file .yuxi/cube-node/node.env -f docker/cube/compose.yml up -d --build
```

在开发节点 Guest 内以管理员运行 `setup-node.sh --nested`，外层 virtiofs 会挂到 `/data/shared/yuxi`；Yuxi 配置对应 `/data/shared/yuxi/threads`、`/data/shared/yuxi/skill-projections`。在应用配置中设 `CUBE_ENDPOINT=http://host.docker.internal:13001` 和 `CUBE_PROXY_PORT_HTTP=18081`。宿主调试分别使用 13000、18080，SSH 为本机 10022。容器仅给可信文件导出节点必要的文件身份能力，没有授予用户 VM。外层 virtiofs 设备显式使用 `queue-size=1024`，缓存策略为 `cache=never`，关闭子挂载通告；实际启动配置由 [run-vm.sh](https://github.com/xerrors/Yuxi/blob/main/docker/cube/run-vm.sh) 拥有。

若安装 Docker 后 SSH 和 CubeAPI 同时超时，用节点控制台执行 `ip -4 route`，检查内层 Docker 网段是否与外层网关重叠。重叠时为外层节点容器选择独立网段，重启后核对 SSH、控制面和代理均可访问。

即使节点健康，调度器也会为系统预留内存。创建首台 VM 遇到 `no more resource` 时，检查 `/data/log/CubeMaster/cubemaster-req.log` 中 `Filter/mem` 的可用量和预留后需求，再决定是否增加节点内存。

开发 Compose 的 API 与 worker 通过显式重启加载源码，前端保留 Vite 热更新；操作命令见[开发环境](../develop-guides/contributing.md#_2-开发环境)。

## 运维与验证

在个人空间的「设备与运行环境」查看实例状态。个人 Cube 未创建时可点击「启动沙盒」，休眠时可点击「唤醒 VM」。两项操作均可独立使用，无需授权 aBridge，也不会登记浏览器。

页面每 15 秒查询一次状态，每秒更新时长，查询不会唤醒 VM。休眠时可悬停查看确认时间，缺少记录时显示「时间未记录」。运行中有操作占用或等待清理时，页面显示「环境使用中，暂不休眠」。空闲倒计时到期后，Runner 再次核对操作和外部服务占用，浏览器控制会话仍有效时会延后休眠，见[沙盒生命周期](../mechanisms/sandbox.md#生命周期与并发)。

在「磁盘」一行点击「查看磁盘用量」读取容量。环境休眠时，按钮显示「唤醒并查询磁盘用量」，查询会恢复环境并重新开始空闲计时。成功后显示上次查询的容量数字和用量条。状态自动刷新独立于磁盘查询。统计系统和主目录所在文件系统，不含共享工作区，也不表示宿主机镜像的物理分摊或独占配额。

重建会清除 VM 中的软件和 Home，保留 Workspace 与 Skills。在运行环境卡片右上角选择「环境操作 → 重建环境」，核对清除范围后确认。

- 若仍有操作占用，请等待执行和清理完成。要提前结束对话命令，在原对话中让智能体用 [`stop_command`](../mechanisms/sandbox.md#对话后台命令) 按编号停止。取消当前对话轮次不会停止已提交的命令。
- 若确认期间实例已替换或故障状态改变，刷新后重新核对并确认。实例失联时先核对 Cube 状态、实例标识与操作标识，恢复执行节点或确认重建，勿手工修改数据库状态。

Runner 暂不可用时，沙盒操作和实时状态查询会失败。先查看 `docker compose logs --tail=100 sandbox-runner`，再用 `docker compose ps sandbox-runner` 确认恢复为 `healthy`。发送一条写入测试文件的对话命令，并从工作区回读内容，核实实际执行和共享挂载。

启用 SELinux 时，若安装停在 Cubestor 启动、CubeProxy 读不到证书，或出口代理无法写日志，先核对审计日志中的拒绝记录。按发行版策略为对应的 JuiceFS 挂载点、缓存目录、证书或日志配置持久文件标签。保留强制访问控制，确认 Cubestor 已挂载 `fuse.juicefs`，代理持续运行且 Runner 就绪。

检查 `systemctl status cube-sandbox-logrotate.{timer,service}`。若轮转反复报告 `/data/log` 下的文件访问被拒，即使 VM 运行正常，日志也可能持续占用磁盘。核对审计日志中 `logrotate` 的拒绝记录，按发行版策略为对应的日志目录配置持久文件标签，再确认下一次轮转成功。

以下测试会创建和销毁 VM。仅在无真实用户的隔离开发拓扑上执行。测试进程需要直连 Cube 以检查文件并清理测试实例。在执行测试的终端导出与 Runner 一致的节点变量，启用认证时通过受控环境提供 `CUBE_API_KEY`。常驻 API 和 Worker 不接收这些凭据。

```bash
export CUBE_TEST_ISOLATED_TOPOLOGY=1
export CUBE_ENDPOINT=http://host.docker.internal:3000
bash scripts/ci/run_cube_tests.sh test/integration/sandbox/test_cube_user_environment.py -q
bash scripts/ci/run_cube_tests.sh test/e2e/test_cube_agent_execution_e2e.py -q
bash scripts/ci/run_cube_tests.sh test/integration/sandbox/test_cube_shared_mount_fuzz.py -q -o junit_family=legacy --junitxml=/tmp/cube-fuzz-results.xml
bash scripts/ci/test_cube_worker_recovery.sh
```

共享挂载持续阻塞时，核对执行节点的 `mount` 进程是否处于 D 状态，以及调用栈是否停在 FUSE 请求等待。节点进程存活和控制面健康只证明服务在线；恢复验收需执行文件和命令并回读产物。维护前停止接收新任务，核对活动 Run 和命令，保存用户环境引用、共享文件备份与字节校验，并在节点停止后备份其磁盘。恢复节点后，核对原实例标识和代次，验证 Home、Workspace、休眠和唤醒，保持已有用户 VM 的软件与配置。

fuzz 使用测试用户、固定 seed、1/2/4/8 并发、4 KiB 至 1 MiB 文件和含空格、引号、中文、换行的文件名；每组包含原子替换、宿主哈希回读和原实例休眠恢复。恢复后先核对休眠前文件的字节，再写入新内容；旧文件缺失时测试必须失败。随机命令覆盖正常及非零退出，核对输出归属与持久句柄清理。报告中的吞吐是该拓扑的批量写入吞吐，延迟包含控制连接和命令收尾；这些样本用于回归与比较，不定义生产容量阈值。

## 路径与部署边界

宿主的 `/app/user-data` 和节点共享目录只供部署使用。模型访问文件时应使用[沙盒路径](../mechanisms/sandbox.md#文件边界)。HTTP 预览按当前对话、应用、用户和 Skill 授权检查访问权限。投影缺失时返回不存在，不能改读平台来源。

部署使用符合当前 Schema 基线的数据与新建用户环境。已有旧挂载 VM、旧附件引用和旧 checkpoint 不会被自动转换或重建；保留资料时先备份，由部署者离线处理路径和结构后核对文件字节及引用。应用不提供双路径读取或旧对象恢复。

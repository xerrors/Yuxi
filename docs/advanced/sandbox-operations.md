# 沙盒配置与运维

本页供部署管理员准备和维护显式选择的 Cube 用户 VM（`SANDBOX_BACKEND=cube`）。默认部署使用 [Container 沙盒](container-sandbox.md)；它提供单租户轻量执行环境，不替代 Cube 的强隔离。Yuxi 固定使用 CubeSandbox v0.7.3，应用服务使用 Compose，执行节点需要专用 Linux/KVM。Yuxi 与 Cube 的 Workspace/Skills 挂载必须指向同一份文件。运行时只装配当前 `SANDBOX_BACKEND`，节点或实例故障会明确失败。

将 `SANDBOX_BACKEND` 设为 `cube`，使用 `docker compose --profile cube up -d` 启动应用和 `sandbox-runner`。生产部署同样把 `--profile container` 换成 `--profile cube`。Runner 不挂载 Docker socket。它通过 Cube SDK 执行模型命令，按 VM 代次和命令句柄核对停止目标。文件工具、环境检查与 Skill 获取保留原入口。数据库与密钥准备见[沙盒数据库与密钥](deployment.md#沙盒数据库与密钥)。

从使用独立服务名 `sandbox-runner-cube` 的版本升级时，先等活动命令结束，在旧版本目录执行 `docker compose --profile cube rm -sf sandbox-runner-cube`。再切换版本启动，确保只有新 Runner 接手命令。

## 个人 Skill 标准目录

模板提供 `~/.agents/skills → /home/user/workspace/agents/skills`，CLI 的全局安装直接进入持久 Workspace。安装命令与发现规则见[管理 Skills](../agents/skills-management.md#安装方式)。

模板更新不修改已有 VM。在已有 VM 内以普通用户执行以下命令补建入口，无需重建环境：

```bash
mkdir -p /home/user/workspace/agents/skills /home/user/.agents
ln -sT /home/user/workspace/agents/skills /home/user/.agents/skills
```

若入口已存在，`ln` 明确失败且保留原内容；用 `readlink /home/user/.agents/skills` 核对目标。若是已有真实目录，先备份并核对其中技能与 Workspace 的同名内容，再由用户显式整理，不能强制覆盖或删除。

## 原生执行节点

在专用执行节点以管理员运行 `docker/cube/setup-node.sh` 安装 Cube，上传 `Dockerfile.user`、`browser_runtime.py`、`browser_view.py` 和 `build-template.sh` 到 `/opt/yuxi-cube` 后运行后者。安装脚本会将该节点的 SELinux 设为 permissive。脚本只用于专用执行节点，不能运行在 Yuxi 应用容器或用户 VM。普通账号 UID/GID 固定 1000，与 API/worker 文件身份一致，禁用 sudo。模板更新只影响新建实例；现有实例采用下文的显式重建流程，并先确认 Home 文件的保留需求。

默认开发工具链为 Node 24、npm/npx、Python 3.13.15、pip、venv、uv/uvx 0.12.6 和 Git。`python`、`python3`、`pip`、`pip3` 指向模板提供的 Python 3.13；Ubuntu 的 `/usr/bin/python3` 保留供系统和内部文件操作使用。项目优先通过 `uv venv` 和 `uv pip install --python .venv/bin/python <package>` 安装依赖，其他 Python 版本由 uv 在用户 Home 中按需管理。

模板预装 `curl wget jq ripgrep file zip unzip`、Noto CJK 和 Poppler PDF 工具。默认 Python 提供固定版本的 Playwright、httpx、BeautifulSoup、Pillow、openpyxl、PyMySQL；uv 新建的独立虚拟环境仍按项目声明依赖。Playwright 配套的 Chromium 和系统库在模板构建时安装，浏览器缓存位于 `/home/user/.cache/ms-playwright`，普通账号可直接通过 `python -m playwright` 或 `playwright` 使用。普通自动化命令默认使用无头浏览器，托管窗口由用户显式启动；包和浏览器需配套升级，实际能力由普通用户的截图、下载及 PDF 产物回读验证。

Skills 页的推荐区提供“浏览器与网页自动化”分组，可按需安装 Vercel [agent-browser](https://github.com/vercel-labs/agent-browser) 或 Microsoft [playwright-cli](https://github.com/microsoft/playwright-cli) 官方 Skill。Skill 提供操作指南，所需 CLI 和浏览器依赖按上游指南安装在用户 VM；预装的 Python Playwright 不提供这两个 CLI。

浏览器 profile、session 与登录状态的复用由所选 CLI 的实际配置管理，系统提示词只负责选择浏览器 Skill。agent-browser 跨浏览器重启保存状态需要显式配置持久 profile 或状态恢复，详见[上游会话文档](https://agent-browser.dev/sessions)。不同用户有各自的 VM Home；显式重建既有 VM 前需按下文确认 Home 数据保留，因为重建可能清除浏览器配置。

配置 Yuxi 的 `.env` / `.env.prod`。Compose 提供端口、模板和下列共享目录的默认值，省略或留空即可使用；不同节点布局通过同名变量覆盖：

```dotenv
CUBE_API_URL=http://<private-node-address>:3000
# 未启用控制面认证时留空
CUBE_API_KEY=
CUBE_PROXY_NODE_IP=<private-node-address>
CUBE_PROXY_PORT_HTTP=80
CUBE_TEMPLATE_ID=yuxi-user
CUBE_NODE_USER_DATA_DIR=/data/shared/yuxi/threads
CUBE_NODE_SKILL_PROJECTION_DIR=/data/shared/yuxi/skill-projections
SANDBOX_IDLE_SECONDS=300
```

两个 `CUBE_NODE_*` 值都是执行节点上的目录，分别与 API/worker 的 `/app/user-data`、`/app/skill-projections` 指向同一份底层文件；容器路径不能直接当成节点路径。示例要求管理员先将这两份存储共享或绑定到执行节点的 `/data/shared/yuxi` 下，符合 CubeMaster 默认的 `/data/shared/` 挂载白名单；设置环境变量不会创建共享挂载。使用其他节点目录时，管理员在 `extra_conf.allowed_host_mount_prefixes` 中显式配置所需窄前缀。

每个用户 VM 只挂载其 Workspace 子目录和授权 Skills 投影，投影只读；平台来源目录、数据库目录、`.env` 和 Docker socket 均不挂载。控制面及数据代理通过私网供 API/worker 访问，不作为公网产品接口开放。VM 默认禁止私网出口，外网包安装可用。

同一用户的不同 Run 复用同一 VM，协作树成员共用 Project Workdir；运行数受当前协作树并发配置约束。模板构建脚本使用 `--cpu 1000 --memory 1024`，实例资源随实际模板决定，更新模板不会调整已有实例。节点容量需要按活跃用户与命令负载测量，执行上限与应用连接池预算见[Agent 并发容量](./agent-concurrency-capacity.md)。

先按本页准备执行节点，再按[快速开始](../intro/quick-start.md)启动应用。更新应用镜像或内置定义时，按[共享内容更新](./deployment.md#共享内容更新与失败重试)停止消费者、执行 app-init 后恢复服务，使用该环境原有的 Compose 与环境文件。

Runner 启动检查控制面、模板及代理。`/api/system/ready` 仍是业务核心依赖门槛；用户在「个人空间 → 设备与运行环境」查看实例状态和磁盘用量。Runner 为候选命令读取用户已保存的环境变量，已启动的进程沿用原环境；保存与验证语义见[用户 Agent 环境变量](./configuration.md#用户-agent-环境变量)。不要把管理密钥放入用户环境或 Skill。

## Cube 浏览器窗口

会话侧栏和独立 `/browser` 页面均可打开本人浏览器；回答中的浏览器链接默认在新标签页打开独立页面。点击「连接浏览器」启动或唤醒本人 Cube 中的 Chromium，画面就绪后点击「操作浏览器」，完成后点击「停止操作」。智能体通过 [aBridge](abridge.md#cube-托管浏览器) 等自动化入口操作同一 Chromium 时，用户仍可使用键鼠。页面变化后，智能体需要重新观察再继续。关闭页面或连接断开会撤销该连接的输入，重新打开时默认只读。

智能体请求人工接管时，接管工具在当前轮次上发布等待点并返回带票据的接管链接，由智能体在回复中发给用户；外部调用方用发起任务的身份查询原 Turn 取得同一个链接。两条路径打开同一个独立接管页面，使用同一等待点、票据和交还流程，交还只释放浏览器控制权，用户回复后任务在新的轮次继续。接管流程见 [Public API 浏览器接管](agents-public-api.md)。

标准 Cube 模板已包含浏览器、显示和观看组件。首次使用从专用账户启动，不需要配置 aBridge。aBridge 可作为可选适配层登记同一份浏览器资料。没有安装原生组件的现有 VM 需要升级模板后才能观看。重建前按下文核对浏览器资料的备份需求。

Cube 数据代理需能将 VM 私有端口 `6081` 路由到观看服务。仅 Yuxi 网关使用该端口。使用自定义反代时，为 `/api/devices/cube-browser/view` 和 `/api/devices/browser-takeover/{turn_id}/{waitpoint_id}/view` 开启 WebSocket 升级。公开页面来源需与 `YUXI_PUBLIC_URL` 或 `YUXI_CORS_ORIGINS` 一致。

## 当前机器的嵌套开发节点

`docker/cube/compose.yml` 与 `run-vm.sh` 仅帮助在当前机器开发验证。准备私有 `node.env`，内容包括 `CUBE_GUEST_BOOTSTRAP_PASSWORD`、`CUBE_DATA_DIR`、`CUBE_SHARED_DIR`、`CUBE_GATEWAY_IP`、`CUBE_KVM_GID`。`CUBE_GATEWAY_IP` 是发布 Cube 控制面和代理端口的宿主机 Docker bridge 地址（常见为 `docker0` 的 `172.17.0.1`，可用 `ip -4 addr show docker0` 查看）；`CUBE_KVM_GID` 是 `/dev/kvm` 的组 ID（`stat -c %g /dev/kvm`）。共享目录应为 Yuxi state 下的 `yuxi`，其中包含 `threads` 和 `skill-projections`。文件与 Home 实例不是节点 qcow2 的迁移包。

```bash
docker compose --env-file .yuxi/cube-node/node.env -f docker/cube/compose.yml up -d --build
```

在开发节点 Guest 内以管理员运行 `setup-node.sh --nested`，外层 virtiofs 会挂到 `/data/shared/yuxi`；Yuxi 配置对应 `/data/shared/yuxi/threads`、`/data/shared/yuxi/skill-projections`。当前 Docker gateway 暴露控制端口 13001、代理端口 18081，宿主调试分别使用 13000、18080，SSH 为本机 10022。容器仅给可信文件导出节点必要的文件身份能力，没有授予用户 VM。外层 virtiofs 设备显式使用 `queue-size=1024`，缓存策略为 `cache=never`，关闭子挂载通告；实际启动配置由 [run-vm.sh](https://github.com/xerrors/Yuxi/blob/main/docker/cube/run-vm.sh) 拥有。

开发 Compose 的 API 与 worker 通过显式重启加载源码，前端保留 Vite 热更新；操作命令见[开发环境](../develop-guides/contributing.md#_2-开发环境)。

## 运维与验证

在个人空间的「设备与运行环境」查看环境状态、占用 Run 和待清理操作。休眠时，状态下方显示已休眠时长，悬停状态可查看平台确认休眠的准确时间。旧记录或外部暂停缺少可确认的时间时，显示「时间未记录」。运行空闲时，系统按实际配置的空闲阈值显示预计休眠倒计时。沙盒命令、独立 VM 内操作和待清理资源占用环境。倒计时到达后，维护循环会再次核对活动操作与待清理资源。详见[沙盒生命周期](../mechanisms/sandbox.md#生命周期与并发)。页面每 15 秒查询一次状态，每秒更新时长。状态查询不会唤醒环境。

在「磁盘」一行点击「查看磁盘用量」读取容量。环境休眠时，按钮显示「唤醒并查询磁盘用量」，查询会恢复环境并重新开始空闲计时。成功后显示上次查询的容量数字和用量条。状态自动刷新独立于磁盘查询。统计系统和主目录所在文件系统，不含共享工作区，也不表示宿主机镜像的物理分摊或独占配额。

重建入口位于运行环境卡片右上角的「环境操作」菜单，只有“重建环境”一个选项，点击后确认清除范围。忙碌时先使用已有 Run 取消入口，等清理确认后重建。实例失联不要手工修改数据库为成功；核对 Cube 状态、实例标识与操作标识，恢复执行节点或确认重建。重建只清除 VM，宿主 Workspace 和 Skills 必须保留。不提供保留软件的冷重启接口，服务进程重启只重连原环境。

```bash
docker compose logs --tail=100 api worker
docker compose exec -T api uv run --no-sync --group test pytest test/integration/sandbox/test_cube_user_environment.py -q
docker compose exec -T api uv run --no-sync --group test pytest test/e2e/test_cube_agent_execution_e2e.py -q
# 可重放的并发 I/O 与命令 fuzz，JUnit properties 保存每组延迟与吞吐
docker compose exec -T api uv run --no-sync --group test pytest test/integration/sandbox/test_cube_shared_mount_fuzz.py -q -o junit_family=legacy --junitxml=/tmp/cube-fuzz-results.xml
# 仅在无其他用户活动的独立测试拓扑中运行两 worker 崩溃恢复测试
CUBE_TEST_ISOLATED_TOPOLOGY=1 bash scripts/ci/test_cube_worker_recovery.sh
```

共享挂载持续阻塞时，核对执行节点的 `mount` 进程是否处于 D 状态，以及调用栈是否停在 FUSE 请求等待。节点进程存活和控制面健康只证明服务在线；恢复验收需执行文件和命令并回读产物。维护前停止接收新任务，核对活动 Run 和命令，保存用户环境引用、共享文件备份与字节校验，并在节点停止后备份其磁盘。恢复节点后，核对原实例标识和代次，验证 Home、Workspace、休眠和唤醒，保持已有用户 VM 的软件与配置。

fuzz 使用测试用户、固定 seed、1/2/4/8 并发、4 KiB 至 1 MiB 文件和含空格、引号、中文、换行的文件名；每组包含原子替换、宿主哈希回读和原实例休眠恢复。恢复后先核对休眠前文件的字节，再写入新内容；旧文件缺失时测试必须失败。随机命令覆盖正常及非零退出，核对输出归属与持久句柄清理。报告中的吞吐是该拓扑的批量写入吞吐，延迟包含控制连接和命令收尾；这些样本用于回归与比较，不定义生产容量阈值。

## 路径与部署边界

VM 直接挂载 `/home/user/workspace` 和只读 `/home/user/skills`，模板在构建时创建这两个目录。API、worker、模板和测试使用同一组固定路径。宿主的 `/app/user-data` 与节点共享目录是存储位置，由 Workspace 管理，不能当成 VM 的路径传给模型。

文件工具可读写当前用户的 Workspace，也可以只读访问已授权的 `/home/user/skills` 投影。HTTP 请求先校验当前 Thread、APP、用户和 Skill 授权；投影缺失返回不存在，不读取平台来源代替。持久文件预览不唤醒 VM；Home 或临时目录中的图片先保存到当前 Project 工作目录再展示。

`grep` 在 Workspace 和只读的共享 Skill 投影中默认最多返回 1000 条匹配，显式 `max_count` 必须为正数。只有发现超出上限的额外匹配才标记截断；恰好达到上限的完整结果保持未截断。

部署使用符合当前 Schema 基线的数据与新建用户环境。已有旧挂载 VM、旧附件引用和旧 checkpoint 不会被自动转换或重建；保留资料时先备份，由部署者离线处理路径和结构后核对文件字节及引用。应用不提供双路径读取或旧对象恢复。重建会清除 VM Home 中的软件和配置，保留 Workspace 和 Skills。

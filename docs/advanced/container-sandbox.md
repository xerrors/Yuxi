# Container 沙盒（轻量执行后端）

本页覆盖默认的 `SANDBOX_BACKEND=container`。需要 VM 隔离时选择 Cube，见[沙盒配置与运维](sandbox-operations.md)。Container 模式用独立 `sandbox-runner` 为每个会话按需创建一个临时容器。同一会话跨 Run 复用，最后一次活动结束后按空闲期限回收。

## 安全定位

普通 Docker/Podman 与宿主共享内核，**不是**多租户强隔离。Container 模式只适合单租户部署、可信代码或本地开发；不可信用户代码应继续使用 Cube 的 Linux/KVM 隔离。本模式不引入 gVisor、Kata 或 Firecracker，也不承诺与 Cube 相同的隔离等级。

只有 `sandbox-runner` 挂载 Docker socket，负责镜像校验、挂载解析、资源限制和容器清理。Runner 使用独立数据库账号读取已登记的 Run 命令、复核执行归属并写入结果。容器查询和专用 Skill 获取使用内网 HTTP 和 Bearer token。配置见[沙盒数据库与密钥](deployment.md#沙盒数据库与密钥)。

## 配置

```dotenv
SANDBOX_BACKEND=container
# 至少 32 个字符；初始化脚本自动生成
SANDBOX_RUNNER_TOKEN=<random-secret>
# 预构建或预拉取的单一镜像；建议使用 digest
SANDBOX_CONTAINER_IMAGE=registry.example/yuxi-sandbox@sha256:<digest>
SANDBOX_CONTAINER_IMAGE_DIGEST=sha256:<digest>
# none 为默认；bridge 会削弱网络隔离
SANDBOX_CONTAINER_NETWORK=none
```

启动时显式启用 profile：

```bash
docker compose --profile container up -d
```

生产 Compose 的 `sandbox-image` 服务负责预拉取镜像。镜像缺失、digest 不匹配、Docker 不可用或 token 未配置时，`sandbox-runner` 会报告未就绪。API 仍接收流量并报告沙盒降级，`execute` 拒绝登记新命令。镜像、资源与空闲期限配置由 Runner 使用。

开发环境可以先构建本地镜像：

```bash
docker build -f docker/sandbox.Dockerfile -t yuxi-sandbox:0.8.0 .
docker image inspect yuxi-sandbox:0.8.0 --format '{{.Id}}'
```

`SANDBOX_CONTAINER_IMAGE` 保留可拉取的 `name:tag` 或 `name@sha256:<manifest-digest>`；把本机镜像 ID（`sha256:...`）写入 `SANDBOX_CONTAINER_IMAGE_DIGEST` 用于校验。生产初始化要求 image 与 digest 非空，runner 在 `YUXI_ENV=production` 时拒绝未固定 digest 的镜像；本地开发允许只配置 tag，runner 会在启动时固定当前镜像 ID，但重启后不会继承该固定值。

Runner 直接运行在宿主机（不在 Compose 内）时，需要把 `SANDBOX_CONTAINER_DATA_MOUNT`、`SANDBOX_CONTAINER_SKILL_MOUNT` 设为本地实际路径，并显式设置 Docker daemon 视角的 `SANDBOX_CONTAINER_HOST_DATA_DIR`、`SANDBOX_CONTAINER_HOST_SKILL_DIR`。API、Worker 和 Runner 使用相同的 `SANDBOX_RUNNER_TOKEN`，供容器查询和 Skill 获取认证。Compose 拓扑使用默认 `/sandbox-data`、`/sandbox-skill-projections`，由 Runner 从自身挂载反查宿主 Source。

## 生命周期

1. Worker 提交命令登记。Runner 轮询到待接手命令后，按部署、用户 UID 和会话的 `thread_id` 创建或复用容器。Worker 在登记时核验执行批次和租约并保存授权的 Workdir。环境就绪后，Runner 根据命令许可在 30 秒内领取。等待与输出规则见[对话后台命令](../mechanisms/sandbox.md#对话后台命令)。
2. 同一会话的命令可复用临时文件、安装的软件和仍在运行的本地服务。两个会话即使使用同一 Project Workdir，也分别使用各自的容器。命令准备、运行及清理期间保留环境。
3. 最后一项活动结束后开始计时。`sandbox-runner` 定时回收达到空闲期限的容器。再次执行时按需创建新容器，Workdir 和持久 Skills 保留。容器异常退出时，后续执行可替换容器。
4. 枚举、容量和清理均限定在部署 scope，Runner 在删除前核对原容器 ID。容器列表由认证接口 `GET /v1/containers` 提供，统计区分正在执行和空闲保留的容器。获批的 `stop_command` 通过 `session_commands` 停止指定命令。Run 收尾与容器回收各自结算。

Workspace 用量扫描通过认证接口 `GET /v1/workspace-mount-owners` 读取可写挂载的归属。已停止的容器仍计入，直到容器删除。

部署 scope 由 Docker 宿主数据根派生。不同数据槽位可共享 Docker daemon，同一数据根使用一个 Runner。空闲会话仅保留临时容器，执行名额与每条命令的时限仍按配置独立约束。

升级时进入维护窗口，停止接收新沙盒命令，在旧部署中排空命令及清理责任。再重启 API、Worker 和 Runner。Runner 独立清扫尚未回收的旧 Run 容器，并保留仍有命令或清理责任的实例。完整停机和数据库步骤见[部署指南](deployment.md#_3-数据库与文件目录)。

## 远程 Skill 获取

扩展页的远程发现、搜索和安装没有聊天 Run。API/worker 经认证 runner 请求启动一次性获取容器，只运行镜像内固定版本的 Skills CLI。参数仅允许发现、搜索和下载指定 Skill；来源白名单仍由 Skill service 执行。容器只挂载本次请求的临时目录，不挂载应用文件、其他 Workspace 或共享 Skill，不注入应用凭据和用户环境变量。来源包中的脚本不会在获取时执行。

获取容器使用独立 bridge 网络，最长执行 300 秒，沿用非 root、只读根文件系统和资源上限。runner 在正常返回前销毁容器。调用方取消时等待当前 HTTP 调用结束；传输失败或 runner 崩溃时，遗留容器由六分钟期限回收。获取容器没有业务 Run，worker 按请求期限识别它，不按“Run 不存在”提前删除。常规聊天容器继续使用部署的网络配置。

升级已有部署时，重新构建或更新包含 `skills@1.7.4` 的沙盒镜像。生产部署同时更新 `SANDBOX_CONTAINER_IMAGE_DIGEST`，使 runner 的镜像校验指向新版本。

## 挂载与镜像

| 容器内路径 | 来源 | 权限 |
|---|---|---|
| `/home/user/workspace/<workdir>` | 当前用户 Workspace 中已绑定的 Project Workdir | 读写 |
| `/home/user/workspace/agents/skills` | 当前用户个人 Skill 持久目录 | 读写 |
| `/home/user/skills` | 当前用户获授权的共享 Skill 投影 | 只读 |
| `/home/user` | tmpfs | 读写及执行 CLI 缓存，随容器销毁 |
| `/tmp` | tmpfs | 读写，随容器销毁 |
| 根文件系统 | 镜像 | 只读 |

runner 从自身容器的 `/sandbox-data`、`/sandbox-skill-projections` 挂载反查 Docker daemon 视角的宿主路径；API/worker 不传宿主路径，模型也不能选择挂载。Workdir 与个人 Skill 目录逐段以 `O_NOFOLLOW` 打开，拒绝 `..`、符号链接、非目录和越界。Skill 投影不存在时跳过该挂载。挂载来源变化时，Runner 在原容器的命令结清后替换容器。原容器仍有待结清的命令时，新的执行请求返回冲突。

容器固定以 `SANDBOX_CONTAINER_UID:GID`（默认 1000:1000）运行；宿主 Workspace 和 Skill 投影必须允许该身份读写/读取。镜像由 [docker/sandbox.Dockerfile](https://github.com/xerrors/Yuxi/blob/main/docker/sandbox.Dockerfile) 构建，包含 Node 24、npm/npx、固定版本 Skills CLI、bash、python3、pip、uv、git、curl、jq、ripgrep、unzip 和常用 Python 库。镜像不包含 sudo，且 root 文件系统只读。

## 资源与网络

默认限制：

| 配置 | 默认值 |
|---|---|
| `SANDBOX_CONTAINER_MEMORY_BYTES` | 1 GiB |
| `SANDBOX_CONTAINER_CPUS` | 1.0 |
| `SANDBOX_CONTAINER_PIDS_LIMIT` | 256 |
| `SANDBOX_CONTAINER_HOME_BYTES` | 256 MiB |
| `SANDBOX_CONTAINER_TMP_BYTES` | 256 MiB |
| `SANDBOX_CONTAINER_MAX_CONTAINERS` | 32 |
| `SANDBOX_CONTAINER_MAX_EXECS` | 8 |
| `SANDBOX_IDLE_SECONDS` | 300 |

会话容器默认使用 `--network none`，并以非 root、`cap-drop ALL`、`no-new-privileges`、只读根和独立 PID/IPC/network namespace 运行。超过预算的输出被截断；内存、pids 超限由 cgroup 显式失败，CPU 超限由 cgroup throttling 限制。设置 `SANDBOX_CONTAINER_NETWORK=bridge` 可给会话容器联网，仅在受控部署中启用。

每条模型命令使用独立进程组，包装进程在来宾内执行硬超时，数据库断开时仍然有效。正常结束、主动停止或超时后，包装进程先发送 TERM，必要时发送 KILL，核实同组进程退出。自然退出码 124 与硬超时分开记录。

输出流中断后，Runner 核对原容器 ID 和命令的退出回执。停止仅针对原进程组。无法确认时返回 `unknown`，保留未完成的清理责任。

## 能力差异

保留：Workspace 文件读写/编辑/搜索、共享 Skill 读取、`execute`、依赖当前 Workdir 或 `/home/user/skills` 的 Skill、附件与 OCR、成果登记/预览/下载、摘要、Memory、MCP、网络搜索、深度研究、协作和定时任务。

文件工具可直接读取和搜索 `/home/user/skills`，无需启动容器。写入只允许在 Workspace 内进行。

Shell 命名空间包含当前会话的 Workdir、当前用户个人 Skill 目录与只读共享 Skill 投影。runner 在启动后建立 `~/.agents/skills → /home/user/workspace/agents/skills`，完成后才接受命令。个人 Skill 目录和 Workdir 文件跨容器保留；其他 Workdir 和其他 Workspace 路径仍只能由文件工具通过宿主边界访问。

在 Container 模式下不可用或语义变化：

- 容器内 Home、安装的软件和 `/tmp` 可跨 Run 复用，随容器回收而清除。
- `--network none` 下，需要联网的 Skill（如图片生成、在线安装依赖）会失败。
- 「设备与运行环境」中的重建和磁盘查询不适用；状态卡显示临时环境。
- 每条命令准备时读取当前用户环境变量。「验证配置」使用一次性容器，独立于会话容器和 Workspace。
- 对话中的个人安装可执行 `npx -y skills add <source> -g -y`，联网安装需要 `bridge`。管理页远程安装使用[独立获取容器](#远程-skill-获取)。网页上传直接进入草稿与确认流程。
- 不提供多镜像、模型自建沙盒、持久 Home 或多租户强隔离。

## Windows 用户数据卷

Windows Docker Desktop 的宿主目录绑定缺少个人 Skill 与 Workspace 原子目录发布所需的 `RENAME_NOREPLACE`。Container 部署可以叠加根目录的 `docker-compose.windows.yml`，让 API、worker、runner 和 storage-init 共用项目隔离的 Linux 用户数据卷。

全新环境在 `.env` 设置 `COMPOSE_FILE=docker-compose.yml;docker-compose.windows.yml`。已有环境切换前先停止用户数据写入，复制原用户数据并校验目录、文件字节和符号链接，再启用覆盖文件。切换 Compose 文件只改变挂载，已有数据需要显式复制。保留原目录供回退。`docker compose down -v` 会删除命名卷及其中的用户文件。

## 运维与验证

```bash
# runner 就绪状态；同时检查 Docker、镜像和挂载根
docker compose --profile container exec sandbox-runner curl -fsS http://localhost:8090/ready

# 只查看受管容器
docker ps -a --filter label=yuxi.managed=true --format '{{.Names}}\t{{.Status}}\t{{.Label "yuxi.environment_key"}}'

# 查看 runner 生命周期日志（不记录命令正文或环境变量值）
docker compose --profile container logs --tail=100 sandbox-runner
```

手工清理只能是运维兜底；正常回收由 Runner 定时执行。删除临时容器后，同一会话再次执行会创建新容器。

真实 Docker 验证：

该测试必须在能访问 Docker daemon、Docker CLI 和宿主数据路径的机器上运行；API 容器不持有 Docker socket，不能通过 `docker compose exec api` 执行：

```bash
docker build -f docker/sandbox.Dockerfile -t yuxi-sandbox:0.8.0 .
cd backend
SANDBOX_CONTAINER_TEST=1 \
SANDBOX_CONTAINER_IMAGE=yuxi-sandbox:0.8.0 \
SANDBOX_CONTAINER_IMAGE_DIGEST="$(docker image inspect yuxi-sandbox:0.8.0 --format '{{.Id}}')" \
uv run --no-sync --group test pytest test/integration/sandbox/test_container_sandbox.py -q
```

完整 API/worker/runner 链路可在已部署的 container 栈上运行：

```bash
TEST_BASE_URL=http://127.0.0.1:5050 \
POSTGRES_URL='postgresql://<user>:<password>@127.0.0.1:<published-port>/<db>' \
E2E_USERNAME=<admin> E2E_PASSWORD=<password> \
CONTAINER_E2E_REPLAY_URL_TEMPLATE='http://host.docker.internal:{port}/v1' \
uv run --no-sync --group test pytest test/e2e/test_container_agent_execution_e2e.py -q
```

该测试启动确定性 OpenAI replay，经真实 Session/Input/Run/Turn 调用 `execute`，用公开 Viewer API 回读 Workdir 文件，并直接查询 PostgreSQL 核对 Run 终态与清理责任。`POSTGRES_URL` 必须指向同一部署，测试进程需要读取 Run 表；API 容器必须能访问 replay 地址。生产 Compose 默认不发布 PostgreSQL 端口，需先建立受控访问或端口转发。

Docker 集成测试读取真实 Docker 事实：镜像、用户、挂载、网络、capabilities、pids/memory/CPU 限制、stdout/stderr/退出码、Workdir 双向字节与 SHA-256、超时/取消后的进程和容器清理、幂等创建/删除，以及工作区外、其他用户、`.env`、Docker socket 和云元数据不可达。具体断言由测试文件拥有；该文件在未设置 `SANDBOX_CONTAINER_TEST=1` 时跳过。

## 已知限制

- 单个 runner 实例；多副本、跨节点调度和水平扩容需要额外设计。
- 容器启动成本高于复用 Cube VM；高并发时受 `SANDBOX_CONTAINER_MAX_CONTAINERS` 限制。
- `stdin` 文件临时写入当前 Workdir，命令启动后立即删除；runner 崩溃时由下一次容器清理移除。
- Podman 需要让 `sandbox-runner` 挂载 Podman 的 Docker 兼容 socket，并把 `SANDBOX_CONTAINER_SOCKET` 指到该路径；本页的默认 Compose 使用 Docker socket。

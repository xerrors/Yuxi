# Container 沙盒（轻量执行后端）

`SANDBOX_BACKEND=container`（默认）由独立的 `sandbox-runner` 为每个会话按需创建临时容器：同一会话的命令跨 Run 复用，最后一次活动结束后按空闲期限回收；Workdir 和个人 Skill 留在宿主文件上，容器内 Home、临时安装的软件和 `/tmp` 随容器消失。需要 VM 隔离或持久用户环境时改用 Cube，见[沙盒配置与运维](sandbox-operations.md)。

## 安全定位

普通 Docker/Podman 与宿主共享内核，容器逃逸和内核漏洞直接落到宿主，只适合单租户、可信代码和本地开发。信任边界集中在 `sandbox-runner`：只有它挂载 Docker socket 并以 `0:0` 运行（等价宿主 root），API 和 Worker 不持有 socket；它用独立数据库账号读写已登记命令与结果；同步操作走内网 HTTP 和 Bearer token，Runner 要求令牌至少 16 个 ASCII 字符，初始化脚本生成 32 个以上；会话容器固定以 `SANDBOX_CONTAINER_UID:GID`（默认 1000:1000）运行，丢弃全部 capability、禁止提权、根文件系统只读。数据库账号与令牌见[沙盒数据库与密钥](deployment.md#沙盒数据库与密钥)。

## 配置

前置条件：已用初始化脚本生成环境文件（开发 `.env`，生产 `.env.prod`）；生产还要求镜像和 digest 非空，digest 以 `sha256:` 开头。

```dotenv
SANDBOX_BACKEND=container
SANDBOX_RUNNER_TOKEN=<random-secret>
SANDBOX_CONTAINER_IMAGE=registry.example/yuxi-sandbox@sha256:<digest>
SANDBOX_CONTAINER_IMAGE_DIGEST=sha256:<digest>
SANDBOX_CONTAINER_NETWORK=none
```

Runner 的配置只来自 Compose 插值（`docker/sandbox-runner.yml` 没有 `env_file`）：漏掉 `--env-file` 时 Runner 可能拿到空令牌，按令牌过短启动失败并反复重启。

```bash
docker compose up -d  # 开发：.env 与 docker-compose.yml
YUXI_ENV_FILE=.env.prod docker compose --env-file .env.prod -f docker-compose.prod.yml up -d  # 生产
```

开发 Compose 的 `sandbox-image` 服务构建 `docker/sandbox.Dockerfile`，生产同名服务只拉取镜像；Runner 自己不拉镜像，读不到本机镜像就启动失败。生产（Runner 的 `YUXI_ENV=production`）缺 digest 会启动失败。环境文件的选择见[生产部署](deployment.md#_1-准备生产配置)。

镜像缺失、digest 不匹配、Docker 不可达、令牌过短或限制值非法都会让 Runner 启动失败；API 照常接收流量，`/api/system/ready` 把 sandbox 标为降级，`execute` 登记新命令前核对就绪，失败即拒绝登记，已登记的命令仍返回原结果。

默认限制：内存 1 GiB、CPU 1.0、pids 256、Home 256 MiB、`/tmp` 256 MiB、最多 32 个容器、单容器 8 条并发命令、空闲 300 秒（`SANDBOX_CONTAINER_*`、`SANDBOX_IDLE_SECONDS`）。会话容器默认 `--network none`，`SANDBOX_CONTAINER_NETWORK=bridge` 可联网，仅在受控部署中启用。

## 生命周期

1. Worker 在事务里登记命令并保存授权的 Workdir。Runner 轮询到待接手的命令后，按部署 scope、用户 UID 和会话 `thread_id` 创建或复用容器，建立 `~/.agents/skills → /home/user/workspace/agents/skills` 后才接受命令。登记满 30 秒无人接手或准备失败时返回 `not_started`。等待与输出规则见[对话后台命令](../mechanisms/sandbox.md#对话后台命令)。
2. 同一会话的命令共用容器，可复用临时文件、装好的软件和仍在运行的本地服务；两个会话即使使用同一个 Project Workdir 也各有容器。
3. 最后一项活动结束后开始计时：Runner 按 30 秒与空闲期限中较短的一个巡检，删除到期且没有待结清命令的容器，已停止的容器没有活动就立即删除；再次执行时按需创建新容器。
4. 枚举、容量和清理都限定在部署 scope 内，Runner 删除前重新核对原容器 ID。

挂载来源变化时，Runner 等原容器命令结清后替换容器，原容器还有待结清命令时新的执行请求返回冲突。容量按运行中的容器计数，达到 `SANDBOX_CONTAINER_MAX_CONTAINERS` 或 `SANDBOX_CONTAINER_MAX_EXECS` 上限时，会话命令返回 `not_started`，同步请求返回 `sandbox_capacity` 冲突。

每条模型命令用独立进程组，包装进程在来宾内执行硬超时；输出流中断、退出回执无法确认时返回 `unknown` 并保留清理责任。

部署 scope 由 Docker 宿主数据根派生，同一数据根只用一个 Runner。升级前按[部署指南](deployment.md#_3-数据库与文件目录)排空命令、确认清理并停机。

## 挂载与镜像

| 容器内路径 | 来源 | 权限 |
|---|---|---|
| `/home/user/workspace/<workdir>` | 已绑定的 Project Workdir | 读写 |
| `/home/user/workspace/agents/skills` | 个人 Skill 持久目录 | 读写 |
| `/home/user/skills` | 授权的共享 Skill 投影 | 只读 |
| `/home/user` | tmpfs | 读写可执行，按 `SANDBOX_CONTAINER_HOME_BYTES` 限容 |
| `/tmp` | tmpfs | 读写不可执行，按 `SANDBOX_CONTAINER_TMP_BYTES` 限容 |
| 根文件系统 | 镜像 | 只读 |

`/tmp` 是 `TMPDIR` 且 `noexec`，装到那里的可执行文件跑不起来，可执行的安装放进 `/home/user`。Workdir 与个人 Skill 目录逐段用 `O_NOFOLLOW` 打开，拒绝 `..`、符号链接和非目录；API 和 Worker 不传宿主路径，模型也不能选挂载，宿主 Workspace 和 Skill 投影必须允许 `SANDBOX_CONTAINER_UID:GID` 读写或读取。

## 远程 Skill 获取

扩展页的远程发现、搜索和安装不经过聊天 Run：API 和 Worker 向 Runner 提交请求，Runner 在一次性容器里运行镜像内固定版本的 Skills CLI。Skill 服务校验来源白名单，Runner 再要求来源是无凭据的 HTTPS、端口 443、不带查询参数；容器只挂载本次请求的临时目录，不注入应用凭据和用户环境变量，来源包里的脚本不会在获取时执行。获取容器用独立 bridge 网络，最长 300 秒，Runner 正常返回前销毁容器，清理未确认时由巡检兜底删除。

对话里用 `execute` 运行 `npx -y skills add <source> -g -y` 走当前会话容器：来源不经过白名单和一次性容器，全局安装直接落到宿主的个人 Skill 目录，联网安装需要 `SANDBOX_CONTAINER_NETWORK=bridge`。升级已有部署时重新构建沙盒镜像，让它与 [Cube 模板](sandbox-operations.md#个人-skill-标准目录)预装同一版本的 Skills CLI，生产部署同时更新 `SANDBOX_CONTAINER_IMAGE_DIGEST`。

## 能力差异

- `--network none` 下需要联网的 Skill 会失败。
- 「设备与运行环境」只显示会话状态，不提供启动、重建、磁盘用量和沙盒浏览器。
- 每条命令准备时读取当前用户环境变量；「验证配置」使用一次性容器，独立于会话容器和 Workspace。
- 不提供多镜像、模型自建沙盒、持久 Home 或多租户强隔离；单个 Runner 实例，多副本和跨节点调度需要额外设计。

## 运维与验证

```bash
docker compose ps sandbox-runner  # 就绪状态，同时检查 Docker、镜像和挂载根
docker ps -a --filter label=yuxi.managed=true --format '{{.Names}}\t{{.Status}}\t{{.Label "yuxi.environment_key"}}'
docker compose logs --tail=100 sandbox-runner  # 生命周期日志，不记录命令正文或环境变量值
```

完成标志：`docker compose ps sandbox-runner` 显示 `healthy`，`/api/system/ready` 的 sandbox 组件不再降级。`not_started` 多为环境准备失败（容量已满、挂载冲突、Workdir 不存在或含符号链接），查 Runner 日志确认；结果为 `unknown` 时不要重跑命令。

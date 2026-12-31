# 生产部署

用仓库根目录的 `docker-compose.prod.yml` 和 `.env.prod` 部署一套生产实例。全新部署按「1. 准备生产配置 → 2. 首次启动 → 4. 验证部署」执行；已有部署先读[数据库与文件目录](#_3-数据库与文件目录)，升级需要短暂停机和成套备份。完成标准是 `/api/system/ready` 返回 `ready`，并且用浏览器完成一次真实登录和对话。

本页适用于当前源码。部署稳定版时，按[对应版本指南](https://github.com/xerrors/Yuxi/blob/v0.8.0/docs/advanced/deployment.md)使用配套的 Compose 和镜像，0.8 的功能与不兼容范围见[0.8.0 更新说明](../develop-guides/releases/0.8.0.md)。试用环境使用独立的 PostgreSQL、对象存储、向量索引和用户文件目录，并保留旧部署及其整套备份；重要数据上线前先在备份环境演练[恢复](#停机备份与恢复演练)。后续命令都在仓库根目录执行。

## 前置条件

需要 Docker Engine 28.0 或更高版本、Docker Compose v2.33.1 或更高版本，以及能访问镜像仓库和模型服务的网络；使用本地 GPU OCR 时准备 NVIDIA Container Toolkit。完全离线的环境要先在联网机器上构建全部本地镜像（API、frontend、MinIO、storage-init 和 Container 沙盒镜像），连同 Compose 引用的仓库镜像一起导出并导入离线主机；`scripts/init.sh` 只拉取构建基础镜像和存储服务镜像，不含 aBridge 镜像和沙盒镜像的 `node:24-bullseye-slim` 基础镜像。

生产 Compose 只把 Web 端口发布到所有网卡，其余端口绑定宿主 `127.0.0.1`，维护用 `docker compose exec` 或受控内网入口。

默认端口见 `docker-compose.prod.yml` 的 `ports`；多套环境分别设置端口变量，aBridge 的请求和 WebSocket 转发到 `127.0.0.1:18765`。

Web 容器只监听 HTTP 80，不负责证书。

对外交付或接收登录、OIDC、API Key 请求前必须前置 TLS 反向代理，只提供 HTTPS 地址；HTTP 仅限本机或受控内网调试。

## 1. 准备生产配置

::: warning 升级前核对公开地址
为兼容旧部署，缺少 `YUXI_PUBLIC_URL` 或 `ABRIDGE_PUBLIC_ORIGIN` 时，生产 Compose 仍会启动，缺失的来源默认指向 `https://localhost` 或 `https://localhost:18765`。远程用户登录 aBridge 时会跳转到自己的电脑。首次部署或升级前，请在生产环境文件中填写两个实际可访问的 HTTPS 来源，并按[接入指南](abridge.md#配置、启动与访问)配置代理。修改后重新创建 API、worker 和 aBridge 容器。
:::

本页的 `docker compose` 命令都带 `--env-file .env.prod` 和 `-f docker-compose.prod.yml`。Compose 文件里的 `env_file` 只把变量注入容器，不参与 Compose 插值。漏掉 `--env-file` 时必填变量读不到，命令直接报错，信息形如 `Set JWT_SECRET_KEY in .env.prod`；必填变量恰好都在 shell 环境里时，端口、状态目录和项目名会退回默认值。

### 用初始化脚本生成

Linux 和 macOS 用 `scripts/init.sh`，Windows PowerShell 用 `scripts/init.ps1`。初始化主机需安装 Python 3.9 或更新版本和 Docker Compose。两个入口都调用 `scripts/init.py`，只用 Python 标准库。单独复制脚本时，请带上 `init.py` 和同平台的 `pull_image.sh` 或 `pull_image.ps1`。

`YUXI_ENV_FILE` 指定配置文件，默认是当前目录的 `.env`。生产部署请指定 `.env.prod` 和 `YUXI_ENV=production`。

- **首次安装**。请使用尚不存在的文件名。脚本生成 PostgreSQL、Neo4j 和 MinIO 凭据、应用安全密钥、加密密钥和 Runner 令牌。Compose 校验和镜像准备都成功后，脚本才创建文件。Linux 和 macOS 的新文件权限为 `600`。
- **已有文件**。脚本只检查配置，不下载镜像，不修改文件或权限。请先备份原件，手工补齐缺项，再重跑检查。即使只有空文件或模板，脚本也不会填入新密钥。配置与所传环境变量冲突时，脚本会指出变量名并退出。

首次部署使用空状态目录和独立项目名。默认沙盒为 Container。下面的 Bash 示例构建沙盒镜像并固定 digest。镜像标签与当前源码版本一致。

```bash
export YUXI_ENV_FILE=.env.prod
export YUXI_ENV=production
export COMPOSE_PROJECT_NAME=production
export YUXI_STATE_DIR=./.yuxi/production/state
export YUXI_INSTANCE_ID=Production
export YUXI_PUBLIC_URL=https://yuxi.example.com
export ABRIDGE_PUBLIC_ORIGIN=https://bridge.example.com
export SILICONFLOW_API_KEY='<siliconflow-api-key>'
export SANDBOX_BACKEND=container
export SANDBOX_CONTAINER_IMAGE=yuxi-sandbox:0.8.1.beta2
docker build -f docker/sandbox.Dockerfile -t "$SANDBOX_CONTAINER_IMAGE" .
export SANDBOX_CONTAINER_IMAGE_DIGEST="$(docker image inspect "$SANDBOX_CONTAINER_IMAGE" --format '{{.Id}}')"
YUXI_INIT_NON_INTERACTIVE=1 ./scripts/init.sh
```

两个入口都支持 `YUXI_INIT_NON_INTERACTIVE=1`。该模式不提问，缺少必填项就会报错。使用其他供应商也要提供 `SILICONFLOW_API_KEY` 才能完成初始化。启动后到「系统管理 → 模型供应商」接入其他供应商。常用配置见[快速开始](../intro/quick-start.md#常见配置)。

**离线准备配置。** 设置 `YUXI_INIT_SKIP_IMAGES=1` 可跳过镜像准备。离线主机仍需安装 Python 和 Docker Compose。只检查已有密钥可执行 `./scripts/init.sh --validate-security-env` 或 `.\scripts\init.ps1 -ValidateSecurityEnv`。该命令允许旧文件缺少加密密钥和 Runner 令牌。请再运行一次不带校验参数的脚本，核对必填项，按下文步骤启动并验证服务。

**保留原密钥。** API 和 worker 必须用原 `YUXI_ENCRYPTION_KEY` 解密已有 OAuth 凭据。升级时如有密钥丢失、留空或损坏，请从同一部署的备份恢复原值。首次安装未指定此变量时，脚本生成 Fernet 密钥。显式空值会报错。取消设置可用 `unset YUXI_ENCRYPTION_KEY`，PowerShell 用 `Remove-Item Env:YUXI_ENCRYPTION_KEY`。

持久凭据不能留空、只写空白或包含制表符、换行等控制字符。内置 PostgreSQL 的密码会拼入连接地址，请保留脚本生成的十六进制密码，避免 `@`、`/`、`%` 或空格等字符改变地址含义。`JWT_SECRET_KEY`、`API_KEY_DERIVATION_SECRET` 和 `SANDBOX_RUNNER_TOKEN` 三者不能重复。每个值至少包含 32 个可打印的 ASCII 字符，首尾不能有空白或引号。

**检查失败。** 请核对脚本提示的配置项、重复定义和未闭合的引号。Compose 校验只读取目标文件。变量引用的值也要写在同一文件中。脚本拒绝符号链接。请勿在初始化期间修改配置。目标名称被另一进程占用时，脚本会停止，保留先创建的文件。

首次创建需要文件系统支持硬链接。若不支持，请使用[手动配置](#手动配置)。强制终止进程可能留下含有配置副本的 `.env.init.*` 私有临时目录。确认初始化进程已退出后再清理。

### 手动配置

新部署可用 `cp .env.template .env.prod && chmod 600 .env.prod` 复制模板并收紧权限。将 `YUXI_ENV` 改成 `production`，手工填写各项。已有配置请先备份，切勿用模板覆盖。初始化脚本只校验已有文件，不补写凭据。未使用的可选持久凭据请省略整行，留空会报错。

存储凭据填写 `POSTGRES_PASSWORD`、`NEO4J_PASSWORD`、`MINIO_ACCESS_KEY` 和 `MINIO_SECRET_KEY`。应用和沙盒还需填写 `JWT_SECRET_KEY`、`API_KEY_DERIVATION_SECRET`、`YUXI_ENCRYPTION_KEY`、`SANDBOX_BACKEND` 和 `SANDBOX_RUNNER_TOKEN`。

沙盒数据库连接二选一。使用内置 PostgreSQL 时填写 `SANDBOX_POSTGRES_PASSWORD`。使用外部 PostgreSQL 时填写 `SANDBOX_POSTGRES_URL`，省略 `SANDBOX_POSTGRES_PASSWORD` 整行，并按[外部库授权要求](#迁移后恢复服务)配置角色。

填写实例标识 `YUXI_INSTANCE_ID` 和公开地址 `YUXI_PUBLIC_URL`、`ABRIDGE_PUBLIC_ORIGIN`。使用 Container 时还要填写 `SANDBOX_CONTAINER_IMAGE` 和 `SANDBOX_CONTAINER_IMAGE_DIGEST`。

模型 API Key 按实际供应商填写，沙盒镜像见[Container 沙盒](./container-sandbox.md#配置)。

生产 Compose 会校验必填变量，缺一项就拒绝启动。`JWT_SECRET_KEY` 和 `API_KEY_DERIVATION_SECRET` 必须彼此不同、没有首尾空白，并在重建时保留原值。`SANDBOX_RUNNER_TOKEN` 使用另一个独立随机值。`YUXI_ENCRYPTION_KEY` 供 API 和 worker 解密已保存的凭据。用下面的命令生成随机值和 Fernet 密钥，再把结果安全地写入 `.env.prod`：

```bash
openssl rand -hex 32
python -c 'from cryptography.fernet import Fernet; print(Fernet.generate_key().decode())'
```

### 选择沙盒后端

Container 与宿主共享内核，Runner 还挂载宿主 Docker socket，等价于宿主 root 权限，只适用于单租户可信代码。生产必须固定镜像 digest。需要强隔离时显式设置 `SANDBOX_BACKEND=cube`，按[沙盒配置与运维](./sandbox-operations.md#原生执行节点)准备节点、模板和共享挂载，按需设置 `CUBE_ENDPOINT` 和 `CUBE_API_KEY`。两种后端使用相同的启动命令。

### 环境隔离与自定义配置文件

换用其他环境文件时，同时指定 `YUXI_ENV_FILE` 和 `--env-file`，让容器注入与 Compose 插值读同一份配置。

同机并行部署为每套环境设置不同的 `COMPOSE_PROJECT_NAME` 和 `YUXI_STATE_DIR`：前者隔离容器、镜像和网络，后者隔离持久文件，默认 `./docker/volumes`，同一目录只允许一套环境写入。

项目名不隔离执行节点和共享挂载，Cube 共享路径另行隔离；复用数据时保持状态目录、节点挂载、实例身份和密钥不变。

换项目名前先停止接收任务，等 Run 和命令清理完并核对原执行环境，再用旧配置执行 `docker compose down`，不加 `-v`。

项目名决定 aBridge 命名卷名称，更名时先把[原数据和凭据卷恢复到新项目](#停机备份与恢复演练)。

## 2. 首次启动

构建应用与存储初始化镜像，再启动完整拓扑：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml build api frontend minio storage-init
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

`build api` 产出的镜像同时供 worker、app-init、sandbox-runner 和 identity-init 使用。aBridge 使用固定 digest 的上游镜像 `ghcr.io/xerrors/abridge:0.5.7`，PostgreSQL、Redis、Neo4j、Milvus 和 etcd 使用仓库镜像，Container 沙盒镜像来自第 1 节。`--no-build` 不会补建缺失的本地镜像，离线环境按前置条件导入全部镜像。

`storage-init` 以 root 在无网络、无平台凭据的轻量容器里设置挂载根的权限，API、worker、app-init、sandbox-runner 和 Milvus 都要等它以退出码 0 结束。初始化失败时，先检查目录是否只读、宿主文件系统是否允许修改属主，以及部署使用的 UID 映射。

`app-init` 以 `1000:1000` 运行，在 PostgreSQL 健康且 `storage-init` 成功后，于数据库锁内初始化空库或核对版本。已有库与镜像版本一致时跳过建表，版本或关键表结构不匹配时初始化器拒绝启动。它随后同步系统配置定义、内置模型供应商、Agent、MCP 和 Skill 来源文件，全部步骤成功后 API、worker 和 sandbox-runner 才启动。已有数据按[数据库与文件目录](#_3-数据库与文件目录)的规程离线升级。

### 可选关闭知识库

知识库默认开启。需要停用时，在同一项目叠加关闭配置；PostgreSQL、Redis、MinIO、代码和数据保持原位：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml -f docker-compose.no-knowledge.yml up -d --no-build
```

关闭配置把 Milvus、etcd、Neo4j 的副本数设为 0，并为 API、worker 和初始化器设置 `YUXI_KNOWLEDGE_ENABLED=false`；同项目已有的三个容器也会停止，无需删除数据卷。切换前停止提交知识库任务，并等待正在执行的任务结束；意外中断的任务仍按已有租约恢复规则收敛，尚未执行的知识库任务和投影清理意图保留，重新开启后继续处理。

关闭时，API 不初始化知识库执行器，不注册知识库管理、图谱、评估、公开知识库与 `/api/mcp` 路由（这些路径返回 404），系统能力发现报告知识库不可用，智能体配置和会话提及中隐藏知识库插件；Agent 的既有选择、MCP 配置和 Skill 定义仍保留，运行时不向 Agent 提供知识库工具。初始化器仍建立、校验原有两域 Schema 并同步内置内容，不清理知识库记录。

重新开启时使用原有完整命令，不叠加关闭配置：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

确认环境文件中的 `YUXI_KNOWLEDGE_ENABLED` 为 `true` 或未设置，然后检查就绪状态并检索已有文档。该开关不是热切换，修改后需要重新创建 API 和 worker。仅设置环境开关不会停止存储容器，停启本地容器应使用上面的 Compose 叠加配置。

### 共享内容更新与失败重试

每次部署都要执行应用初始化；Schema 没有变化时，它也会同步内置内容。系统配置值、Agent 名称与配置、供应商凭据与地址、MCP 和 Skill 的启用状态，按各业务域的规则保留；由代码拥有的定义和内置 Skill 文件，按当前镜像刷新。初始化只挂载 Skill 来源目录，不访问用户工作区和 Milvus 数据。

涉及数据库版本变化时，先按[数据库升级步骤](#_3-数据库与文件目录)排空命令并备份。更新镜像或内置定义后，在没有活动任务时停止 API、worker 和 Runner，再运行应用初始化并启动消费者：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml stop api worker sandbox-runner
docker compose --env-file .env.prod -f docker-compose.prod.yml up --no-deps --force-recreate --exit-code-from app-init app-init
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

上述更新步骤要求 PostgreSQL 健康、`storage-init` 成功、目标镜像已构建或拉取，每条命令成功后再执行下一条。初始化失败时查看 `app-init` 日志，修正后重跑，不要直接启动消费者绕过失败。新空库建表失败会清理该初始化器留下的半成品；共享内容同步失败会保留已完成的步骤和已有数据，幂等重跑即可补齐剩余内容。多个阶段各自包含独立的事务和文件操作，不保证整体原子回滚。

## 3. 数据库与文件目录

当前版本是 **business 4 / knowledge 3**。业务库新增 Run 投递表，知识库新增图谱状态、图片版本和旧解析产物的回收信息。空库运行目标版本的 `app-init`。已有库升级需要停机。

请核对旧部署的发行标签，并在 PostgreSQL 查询两个域的版本。

```sql
SELECT domain, version FROM yuxi_schema_migrations ORDER BY domain;
```

两条升级路径都要检查知识库写任务。同一库有多个排队或运行中的处理任务时，升级会中止。请用旧版完成或取消这些任务，确认作业已经结束，再停机备份。升级会保留已有清理记录。旧图谱涉及未完成的清理或撤销时，升级后会显示“图谱已暂停”。请管理员核对文件，按[构建知识图谱](./knowledge-base-graph.md#构建知识图谱)重建全库图谱。普通检索仍可用。

### 从 business 3 / knowledge 2 升级

先按[冷备规程](#停机备份与恢复演练)完成第 1 至 3 步。保持服务停机，使用原配置、原项目名和目标版本的 API 镜像。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --wait postgres
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps \
  api uv run --no-sync --no-dev python -m yuxi.migrations.dispatch_and_cleanup
```

命令核对两个域的版本和知识库写任务，表结构、图谱清理记录和版本号在同一事务内提交。重复执行时只检查结构。查询版本，确认结果为 business 4 / knowledge 3 后，按[迁移后恢复服务](#迁移后恢复服务)启动服务。不要混用新旧 API 和 worker。

版本或结构检查失败时，请保留备份，按对应版本的升级规程处理。不要手工改版本号。

### 从正式 v0.8.0 升级

起点为 business 2 / knowledge 2。插件迁移会一并完成投递表和知识库的升级，无需另跑上面的命令。

1. **排空任务**。停止接收新请求和定时触发，用旧版完成或取消未结束的任务和[旧协作工具调用](#切换会话协作插件)，排空待消费的 Input 和沙盒命令，等待旧 Runner 完成清理。Cube 部署还须让现有 VM 休眠，Container 部署须确认旧 Run 容器已回收。
2. **确认无残留**。在旧版数据库确认下面的计数为零，再停止旧版。`sandbox_commands` 是旧版的同步命令表，升级会删除它并新建 `session_commands`，所以这项检查只能在旧库执行，旧库里查不到 `session_commands`。离线升级会在事务内再次检查非终态 Run、待消费 Input、可恢复 Turn 和这张表。若仍有占用，请让旧版完成清理后重试，不要删除记录或手工更改状态。

   ```sql
   SELECT count(*) FROM sandbox_commands;
   ```

3. **冷备**。停止写入并执行[冷备规程](#停机备份与恢复演练)的第 1 至 3 步。备份完成后保持 Web、API、worker 和 Runner 停机，单独启动原 PostgreSQL 并等待健康。Compose 命令沿用该实例的环境文件、项目名和叠加配置。

   ```bash
   docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --wait postgres
   ```

4. **迁移**。保留原工作区和 Skill 挂载，用目标 API 镜像导出、审阅并应用[升级计划](../agents/skills-management.md#从运行依赖升级)。`apply` 在同一事务完成插件配置转换和业务表结构升级。已有 VM 保留原实例与代次；迁移不校验休眠状态，`pause_check_required` 对已有记录默认 false。新旧版本的 API、Worker 和 Runner 不能混跑。
5. **恢复服务**。按[迁移后恢复服务](#迁移后恢复服务)启动目标版本。接流量前核对 business 4 / knowledge 3，确认原会话可访问。使用 Cube 时还要核对已有 VM 的实例标识和代次。

其他版本按匹配标签的规程和成套备份单独处理。回退需恢复旧代码、数据库和同一停写时点的文件。

### 切换会话协作插件

用旧版完成或取消仍有旧协作工具调用的轮次。检查停在 `wait_inputs`、`wait_sessions` 或旧版 `wait(target=...)` 的轮次，以及同一批工具里还有旧协作调用待执行的轮次。旧收件箱中仍有需要处理的定向消息时，请在旧版运行收件会话并确认已处理。新版保留旧收件箱表，停止读取和写入，不会把旧消息重新排队。

从 v0.8.0 升级会删除协作名称和路径列。协作会话缺少标题时沿用原名称。自定义提示词中的 `create_session(name=...)` 请改用 `title`，发送、等待和取消请使用 `thread_id`，移除路径参数。已有会话沿用保存的协作插件选择。需要主动协作时，请按[会话协作说明](../agents/session-cooperation.md#启用会话协作)选择插件并新建会话。

### 切换 MCP 工具命名版本

工具命名切换不修改表结构、历史消息或个人凭据，不需要数据迁移。新版拒绝执行缺少逐调用来源记录的旧等待调用，并返回工具错误供模型重新选择；已完成对话可在原线程续聊。回滚前须关闭提交入口、暂停定时触发，用当前版本完成或正常取消所有未结束的 Turn，再停止全部 API 和 worker 切换镜像；旧版不识别来源记录，不能安全恢复新版等待点。

### 沙盒数据库与密钥

每套部署运行一个 `sandbox-runner`，API 和 Worker 经 `SANDBOX_RUNNER_URL` 访问，默认 `http://sandbox-runner:8090`。

两种后端都要独立的随机 `SANDBOX_RUNNER_TOKEN`，由 API、Worker 和 Runner 共享；Runner 只在受信内网提供服务，令牌泄露即可调用内部沙盒操作。

升级时保留已有密钥和密码。旧版本尚未使用 Runner 令牌或内置 PostgreSQL 的 `SANDBOX_POSTGRES_PASSWORD` 时，用 `openssl rand -hex 32` 为每个新增项生成独立的值，写入原配置文件。重跑初始化脚本只会校验文件。

内置库由 `app-init` 创建角色 `yuxi_sandbox` 并按后端更新权限；切到 Container 时撤销 Cube 专用授权，更换已有密码时同步轮换角色密码。

外部库设置 `SANDBOX_POSTGRES_URL`，角色权限按[迁移后恢复服务](#迁移后恢复服务)配置。

### 迁移后恢复服务

1. 构建或拉取新版镜像，保持 API、Worker 和 Runner 停机。先运行 `storage-init`，再按[共享内容更新](#共享内容更新与失败重试)运行 `app-init`。两种后端的初始化都会安装或更新计划检查授权函数。
2. 仅使用外部 PostgreSQL 时，请管理员按下文授权范围更新专用角色。Runner 与应用须连接同一数据库和业务 Schema。应用角色需要更新业务表结构、在该 Schema 创建函数、读取 `background_jobs` 和 `scheduled_agent_runs`，重跑时须拥有已安装的授权函数。使用内置库可直接进行第 3 步。
3. Container 部署按[远程 Skill 获取](./container-sandbox.md#远程-skill-获取)核对沙盒镜像及其 digest。Cube 部署按[节点配置](./sandbox-operations.md#原生执行节点)核对节点地址和模板。启动 API、Worker 和 Runner。核对 Runner 的容器健康状态、API 的 `/api/system/ready`、已有会话和知识访问后接流量。

外部库授权以 Runner 授权脚本（`backend/yuxi/migrations/sandbox_role.py`）的 `GRANT` 和 `REVOKE` 为准，按部署替换角色名并撤销旧版多余的整表权限。

Runner 需要业务 Schema 的 `USAGE` 和 `yuxi_schedule_check_owner(text, text, text)` 的 `EXECUTE`；对 `agent_envs`、`agent_runs` 读取指定列。

对 `sandbox_executions` 查询、删除并按列插入和更新；对 `session_commands` 按列读命令和 Workdir，更新输出及游标；旧表 `sandbox_commands` 已随迁移删除。

仅 Cube 部署另需对 `user_sandboxes` 查询、插入和更新，并读取 `agent_runs` 的 `worker_id` 和 `lease_expires_at`。

### 检查 PostgreSQL 会话时区

Compose 自带的 PostgreSQL 默认 UTC，含数据库日志。

换用新配置启动后，保留原数据卷时，没有显式覆盖的新连接也继承 UTC，无需对旧库执行 `ALTER DATABASE`，也无需迁移已存时间戳。

`POSTGRES_URL` 指向外部实例时，Compose 不改其默认设置。

在 API 容器内按应用实际的角色、数据库和连接参数执行 `SHOW TimeZone`，并查 `pg_settings` 中 `TimeZone` 的 `source`；不打印连接串，不改数据库。

连接后另设时区的使用方在其实际会话中检查。

`source` 为 `database`、`user` 或 `database user` 时，在 `pg_db_role_setting` 核对数据库、角色或两者，确认范围后只移除对应设置，不批量改其他数据库或角色。

为 `client` 或 `session` 时检查连接参数或连接后的 `SET TimeZone`，不改数据库默认值；未发现覆盖再查实例默认时区。

修正后让相关连接池重新建连，再验证 `SHOW TimeZone`；已写错的时间不会因此修复，需单独核查。

## 4. 验证部署

先看容器状态：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml ps
```

生产 Web 入口默认是 `http://<host>/`。部署在反向代理后并配置 TLS 后，应使用 HTTPS。

```bash
curl --fail http://localhost/api/system/health
curl --fail http://localhost/api/system/ready
```

`/api/system/health` 只表示 API 进程存活；`/api/system/ready` 表示启动完成、PostgreSQL 与 Redis 可用，并且兼容 worker 正在提供健康租约，未就绪时返回 HTTP 503，`--fail` 会失败。沙盒不可用时，API 仍可就绪，并在 `components.sandbox` 中报告降级。

就绪接口返回 `ready` 后，再用浏览器完成登录和一次真实对话。健康或就绪状态不能证明知识库、模型、沙盒或外部服务的业务链路正确。

公开头像和智能体图片通过同源 `/minio/public/...` 只读代理访问，代理只接受 GET 和 HEAD，其他 `/minio/` 路径返回 404。知识库等私有 bucket 不经过该代理。不要把 MinIO 的对象 API 或控制台暴露到公网。需要单独的静态资源域名时，设置 `MINIO_PUBLIC_URL`，并在域名侧保持同样的只读限制。

## 维护与故障排查

### 查看日志

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml logs --tail=200 api worker
docker compose --env-file .env.prod -f docker-compose.prod.yml logs -f api worker
```

### 停机备份与恢复演练

这里的步骤适用于同一版本、同一组组件版本的整套状态恢复。备份必须同时包含 PostgreSQL、MinIO、Milvus/etcd、Neo4j、Redis、用户 Workspace、Skills 来源及投影，并单独安全保存环境文件、两个应用安全密钥和镜像版本或 digest。Container 的 Home 与临时软件在容器回收后清除。显式选择 Cube 时，应用目录不包含节点磁盘和 VM Home；要保留用户安装的软件与配置，按[沙盒运维](./sandbox-operations.md#运维与验证)另行备份节点，并保留实例身份与原挂载路径。

1. 关闭外部入口，等待正在执行的 Run、待派发 Input、后台作业和沙盒命令收敛；暂停定时任务的触发来源。确认用户 VM 已空闲，按执行节点的停机规程保存节点状态。
2. 停止 Web、API、worker、Runner 和 aBridge，再停止全部本次部署的存储服务。不要复制仍在写入的 PostgreSQL、etcd、Neo4j 或对象目录。
3. 对配置中的实际状态目录执行冷备份，保留数字属主、文件模式、符号链接和必要的扩展属性；外置共享目录或符号链接目标必须独立纳入同一批备份。同步备份 Compose 项目的 `abridge-data`、`abridge-identity`、`abridge-client`、`abridge-admin` 和 `abridge-host` 命名卷。旧部署若通过 `YUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE` 挂载私钥，还须单独备份该文件。
4. 把备份解到新的空目录，核对文件摘要与数字属主。在首次启动 `identity-init` 前恢复目标项目的命名卷和原有密钥，否则空卷会生成新凭据。所有 bind mount、节点共享路径和实例身份必须与恢复方案一致，不能让新旧实例同时写同一目录。
5. 用相同镜像启动存储、`identity-init`、aBridge、`app-init`、Runner、API、worker 和 Web。核对 aBridge 登录和原有设备授权。核对 Schema、readiness、原用户登录、会话最终结果、反馈、知识文件正文与检索、原始对象字节、图谱及用户文件；再提交一条新对话，确认恢复后的写入链路可用。

以下示例只处理本地状态目录和环境文件。命名卷与外置私钥位于 `STATE_DIR` 之外，需按上面的步骤另行备份和恢复。按现场环境设置绝对路径；环境文件含凭据，备份目录只允许运维身份读取。

```bash
STATE_DIR=/absolute/path/to/yuxi-state
BACKUP_DIR=/absolute/path/to/backup
RESTORE_DIR=/absolute/path/to/empty-restore-state

docker compose --env-file .env.prod -f docker-compose.prod.yml stop frontend api worker sandbox-runner
docker compose --env-file .env.prod -f docker-compose.prod.yml stop
sudo install -d -m 0700 "$BACKUP_DIR"
sudo tar --numeric-owner --acls --xattrs -cpf "$BACKUP_DIR/state.tar" -C "$STATE_DIR" .
sudo install -m 0600 .env.prod "$BACKUP_DIR/env.prod"
sudo sha256sum "$BACKUP_DIR/state.tar"

sudo install -d -m 0700 "$RESTORE_DIR"
sudo tar --numeric-owner --acls --xattrs -xpf "$BACKUP_DIR/state.tar" -C "$RESTORE_DIR"
```

恢复前复制出独立环境文件并把 `YUXI_STATE_DIR` 指向 `RESTORE_DIR`，使用 Cube 时同步准备节点共享路径；通过 `YUXI_ENV_FILE` 和 `--env-file` 使用该文件。已有 VM 的挂载引用不会随环境变量自动改变，换路径或换节点时必须先验证其映射与节点恢复，不用重建空 VM 冒充保留原环境。完成上述业务回读前，不切换真实入口。合成数据的小规模演练只证明该版本的恢复链路，生产数据量下的恢复时间仍需现场测量。

### 核对知识库未引用对象

导入或解析期间进程退出、数据库提交回执丢失，都可能在 MinIO 留下额外副本。这项检查只用于本地 Milvus 知识库。日常文件删除和旧版本回收由 worker 处理。

1. 按[冷备规程](#停机备份与恢复演练)完成第 1 至 3 步。确认使用当前版本的数据库和 API 镜像。所有共享这套存储的 API、worker 和其他写入进程都要停机。命令能检测目标库排队和执行中的写任务，无法发现尚未登记的上传。
2. 用原项目名、原配置启动 PostgreSQL 和 MinIO。把 `<kb-id>` 换成目标库 ID。每次只检查一个库。

   ```bash
   docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --wait postgres minio
   docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps \
     api uv run --no-sync --no-dev python -m yuxi.modules.knowledge.offline_cleanup --kb-id '<kb-id>'
   ```

3. 命令只列出符合当前路径格式的未引用原件和 Markdown 对象及数量，不删除对象。它跳过待删除或处理中的文件、其他库仍引用的对象、暂存文件和图片。请对照备份核对列表。遇到活动写任务时，先恢复原服务处理任务，再从第 1 步开始。
4. 用原项目名和配置执行 `docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build`。按[验证部署](#_4-验证部署)核对服务，打开原文件和正文，确认检索结果。

### Milvus 3 全新部署

Milvus 镜像 `v3.0.2` 与后端锁定的 PyMilvus 3.0.5 配套部署，知识库与图向量通过 `MILVUS_DB` 使用同一个数据库，默认 `yuxi`。Compose 使用 Woodpecker 的对象存储模式，MinIO 固定到支持条件写入的版本；`storage-init` 在 API、worker 和 Milvus 启动前设置各自绑定目录的 UID/GID，初始化失败会阻止启动。

可以丢弃全部数据时，停掉当前 Compose project，在对应环境文件中把 `YUXI_STATE_DIR` 指向一个新的空目录，例如 `/srv/yuxi/state-milvus3`，再重新构建并启动完整拓扑。开发环境使用 `docker-compose.yml`，生产环境使用这里的 `.env.prod` 与 `docker-compose.prod.yml`。新目录会同时重置 PostgreSQL、对象存储、图谱、工作区和向量索引，需要重新初始化管理员、模型供应商和知识库，再上传、解析、索引文档。不要把旧的 PostgreSQL 文件记录和空的 Milvus 索引混用。

检查 `storage-init` 和 `app-init` 已成功退出，并确认 `/api/system/ready` 返回就绪。再按[知识库教程](../intro/knowledge-base.md#_3-验证检索)确认文件为 `indexed`，三个检索模式返回目标文件的片段。集合的模型或 schema 不匹配时会显式报错，查询不会自动删除集合；需要修正部署状态并重新建立知识库。

## 跨域（CORS）

使用[沙盒浏览器](./sandbox-operations.md#打开沙盒浏览器)时，即使前端与 API 同源，也要在 `YUXI_PUBLIC_URL` 或 `YUXI_CORS_ORIGINS` 中明确配置前端来源，WebSocket 握手不接受通配符。生产环境不会默认允许浏览器跨域请求，多个来源用逗号分隔；普通 HTTP 请求在前端与 API 同源时可留空。设置为 `*` 会关闭 CORS credentials 支持，依赖跨域 Cookie 的请求无法携带该登录状态，生产浏览器入口应列出明确来源。修改环境文件后重新创建 API 容器。

## 第三方组件和许可证

Yuxi 本体使用 MIT License。Compose 依赖以独立进程运行，Yuxi 通过公开协议访问它们；第三方组件的许可证不会因为使用 Compose 就变成 MIT。

主要组件与许可证：Neo4j Community `neo4j:5.26.29`（GPL-3.0-only）、MinIO（AGPL-3.0，本地构建）、Milvus `milvusdb/milvus:v3.0.2` 和 etcd `quay.io/coreos/etcd:v3.5.25`（Apache-2.0）。

PostgreSQL `postgres:16`（PostgreSQL License）、Redis `redis:7.4.10-alpine`（RSALv2 / SSPLv1，均非 OSI 许可证）；可选 MinerU 以 `docker/mineru.Dockerfile` 与上游许可证为准。

这些版本都是镜像 tag，只有写死的 tag 才有版本预期，`postgres:16` 随重新拉取可能变化。

清单只覆盖主要镜像本体，不是完整软件物料清单；离线交付前按实际 digest 核对许可证、版权声明和对应源码。

如果向第三方再分发包含 GPL/AGPL 软件的镜像，需要保留许可证文本和上游声明，并按对应许可证第 6 节提供匹配的完整对应源码或有效的书面源码要约。通过网络提供服务、修改 AGPL 组件或把组件集成进同一程序时，义务可能不同，不能只附一个上游链接就视为完成。

需要 Neo4j 企业版功能或商业支持时，新建 `docker-compose.enterprise.yml` 覆盖 `graph` 镜像，并注入 `NEO4J_ACCEPT_LICENSE_AGREEMENT: "yes"`。

先用 `docker compose --env-file .env.prod -f docker-compose.prod.yml -f docker-compose.enterprise.yml config --quiet` 验证合并配置可解析，再合并启动该服务。

只把变量写进 `.env.prod` 不生效，`graph` 使用显式 `environment` 列表。

设置该变量即接受 Neo4j 商业许可，获取与合规由部署方负责；替换镜像不会迁移或改变现有数据卷。

# 生产部署

本页说明如何用 Docker Compose 全新部署 Yuxi 并验证服务状态。重要数据上线前请先在备份环境演练恢复。

0.8 的功能与不兼容范围见[0.8.0 更新说明](../develop-guides/releases/0.8.0.md)。试用环境使用独立 PostgreSQL、对象存储、向量索引和用户文件目录，保留旧部署及其成套备份。

## 前置条件

- Docker Engine 28.0 或更高版本；
- Docker Compose v2.33.1 或更高版本；
- 能访问所需镜像和模型服务的网络；
- 使用本地 GPU OCR 时准备 NVIDIA Container Toolkit。

生产 Compose 默认不把 PostgreSQL、MinIO、Neo4j 和 Milvus 管理端口发布到公网。维护这些服务时，优先使用 `docker compose exec` 或受控的内网入口。

::: danger 公网部署必须先配置 TLS
生产 Compose 自带的 Web 容器只监听 HTTP 80 端口，不负责证书和 HTTPS。把服务交给公网或接收登录、OIDC、API Key 请求前，必须在前面配置 TLS 反向代理，并只把 HTTPS 地址提供给用户和外部系统。HTTP 仅适合本机或受控内网调试。
:::

## 1. 准备生产配置

::: warning 升级前核对公开地址
为兼容旧部署，缺少 `YUXI_PUBLIC_URL` 或 `ABRIDGE_PUBLIC_ORIGIN` 时，生产 Compose 仍会启动，缺失的来源默认指向 `https://localhost` 或 `https://localhost:18765`。远程用户登录 aBridge 时会跳转到自己的电脑。首次部署或升级前，请在生产环境文件中填写两个实际可访问的 HTTPS 来源，并按[接入指南](abridge.md#配置、启动与访问)配置代理。修改后重新创建 API、worker 和 aBridge 容器。
:::

本文适用于[当前源码](../intro/quick-start.md#_1-下载代码)。部署稳定版请按[对应版本指南](https://github.com/xerrors/Yuxi/blob/v0.8.0/docs/advanced/deployment.md)使用配套的 Compose 和镜像。已有正式版部署先阅读[数据库与文件目录](#_3-数据库与文件目录)。后续命令在仓库根目录执行。

Linux/macOS 可以使用初始化脚本准备 `.env.prod`。默认使用 Container；先构建固定的沙盒镜像，再通过安全环境注入模型 Key。首次部署使用空状态目录和独立项目名。沙盒镜像标签应与当前源码版本一致。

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

初始化脚本当前无条件要求 `SILICONFLOW_API_KEY`；即使生产使用其他供应商，也需提供该变量完成初始化，其他供应商在启动后于「系统管理 → 模型供应商」接入。

Container 共享宿主内核，适用于单租户可信代码；生产必须固定镜像 digest。需要强隔离时显式设置 `SANDBOX_BACKEND=cube`，按[沙盒配置与运维](./sandbox-operations.md#原生执行节点)准备节点、模板和共享挂载，按需设置 `CUBE_ENDPOINT` 和 `CUBE_API_KEY`。两种后端使用相同的启动命令。Docker 项目名只接受小写字母、数字、连字符和下划线，因此显示名称 `Production` 对应项目名 `production`。

脚本接受环境变量覆盖，并生成缺失的 PostgreSQL、Neo4j、MinIO 凭据、两个独立应用安全密钥及 runner 认证密钥；已有非空安全密钥无效时明确失败，不自动轮换。重建时保留配置文件及原有密钥，避免用临时环境变量覆盖已有生产凭据。开关、优先级和模型 Key 输入见[常见配置](../intro/quick-start.md#常见配置)。

也可以复制模板，手动编辑 `.env.prod` 并设置文件权限：

```bash
cp .env.template .env.prod
chmod 600 .env.prod
```

至少填写：

```dotenv
POSTGRES_PASSWORD=<strong-postgres-password>
NEO4J_PASSWORD=<strong-neo4j-password>
MINIO_ACCESS_KEY=<strong-minio-access-key>
MINIO_SECRET_KEY=<strong-minio-secret-key>
JWT_SECRET_KEY=<random-value-at-least-32-characters>
API_KEY_DERIVATION_SECRET=<another-random-value-at-least-32-characters>
SANDBOX_BACKEND=container
SANDBOX_RUNNER_TOKEN=<another-random-value-at-least-32-characters>
YUXI_ENCRYPTION_KEY=<fernet-key>
SANDBOX_POSTGRES_PASSWORD=<independent-hex-password>
SANDBOX_CONTAINER_IMAGE=<prebuilt-sandbox-image>
SANDBOX_CONTAINER_IMAGE_DIGEST=sha256:<image-id>
YUXI_INSTANCE_ID=<stable-instance-name>
YUXI_PUBLIC_URL=https://yuxi.example.com
ABRIDGE_PUBLIC_ORIGIN=https://bridge.example.com
```

JWT 与 API Key 派生这两个应用安全密钥必须彼此不同、没有首尾空白，并在重建时保留原值。可以用下面的命令生成随机值，再把结果安全地写入 `.env.prod`；runner 使用独立随机密钥，镜像准备见[Container 沙盒](./container-sandbox.md#配置)：

```bash
openssl rand -hex 32
```

模型 API Key 按实际使用的供应商填写。生产 Compose 所有必填项都通过变量校验，缺失时会拒绝启动。

后续命令必须显式使用 `--env-file .env.prod`。Compose 的 `env_file` 负责把变量注入容器，但不会替代 Compose 文件插值所需的 `--env-file`。

### 环境隔离与自定义配置文件

开发配置的容器环境文件默认为 `.env`，生产配置默认为 `.env.prod`。使用其他文件时，同时指定 `YUXI_ENV_FILE` 和 `--env-file`，让容器注入与 Compose 插值读取同一份配置：

```bash
YUXI_ENV_FILE=.env.staging docker compose --env-file .env.staging -f docker-compose.prod.yml config --quiet
YUXI_ENV_FILE=.env.staging docker compose --env-file .env.staging -f docker-compose.prod.yml up -d --build
```

同机并行部署时，在各自的环境文件中设置不同的 `COMPOSE_PROJECT_NAME` 和 `YUXI_STATE_DIR`；项目名隔离应用容器、镜像与 Compose 网络，数据目录隔离持久文件。Cube 用户 VM 的引用保存在各自 PostgreSQL，节点共享路径需要另行隔离；Compose 项目名不会创建隔离的执行节点或共享挂载。默认数据目录为 `./docker/volumes`，同一目录只允许一套运行中的环境写入。已有部署更换项目名前，先停止接收任务、等待 Run 和命令清理并核对原执行环境，再用旧配置执行 `docker compose down`（保留数据，不加 `-v`）。项目名决定 aBridge 命名卷的名称。更名时需先将[原数据和凭据卷恢复到新项目](#停机备份与恢复演练)，再用新配置启动。复用数据时保持状态目录、节点挂载、实例身份和密钥不变。

[aBridge 设备服务](abridge.md) 随 Yuxi 启动。请把两个示例地址换成实际 HTTPS 来源，并将 aBridge 的请求和 WebSocket 转发到 `127.0.0.1:18765`。多套部署分别设置 `YUXI_ABRIDGE_PORT`。

生产 Web 端口通过 `YUXI_FRONTEND_PORT` 设置，默认 80；API 默认发布到 `127.0.0.1:6050`，管理服务端口也只绑定回环地址。具体默认值由 `docker-compose.prod.yml` 的 `ports` 定义；多套生产环境还需分别设置端口，启用 `all` profile 时包括 `YUXI_MINERU_PORT`。开发环境的端口隔离示例见[并行开发环境](../develop-guides/parallel-worktree-environments.md)。

MinIO 将同一宿主数据目录挂载到容器 `/data`，Neo4j 将日志目录挂载到 `/logs`；这两个容器内路径的调整不要求移动宿主文件。

## 2. 首次启动

构建应用与存储初始化镜像，再启动完整拓扑：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml build api frontend minio storage-init
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

Compose 自动创建缺失的挂载目录，`storage-init` 在无网络、无平台凭据的轻量容器中设置以下挂载根的权限。API、worker 与 Milvus 必须等待其退出码为 0 才启动；初始化失败时，先检查目录是否只读、宿主文件系统是否允许修改属主，以及部署使用的 UID 映射。

| 目录 | UID:GID | 模式 |
| --- | --- | --- |
| `yuxi/threads`、`yuxi/skill-sources`、`yuxi/skill-projections` | `1000:1000` | `0700` |
| `milvus/milvus`、`milvus/logs` | `999:999` | `0755` |

以上路径均相对 `YUXI_STATE_DIR`。候选 `v0.8.1.beta2` 还以 `1000:1000` 和 `0700` 初始化 `yuxi/threads/.workspace-usage` 及其 `locks` 子目录。初始化可重复运行，仅调整列出的目录本身。恢复备份时保留原数字属主，历史内部权限错误由部署者离线处理。PostgreSQL、Redis、MinIO、Neo4j 继续遵循各自镜像的存储初始化契约。

API、Web 与 MinIO 的项目文件在构建时明确权限：源码和配置归 root 持有，普通文件可读、目录可进入、入口脚本可执行；API 与 worker 仍以 `1000:1000` 运行，仅在专用数据与运行目录写入。构建输入的 `600/700` 模式不会使镜像内的项目文件失去可读性。开发 Compose 的源码 bind mount 使用宿主文件实际权限，宿主 checkout 仍须允许容器用户读取与遍历；镜像权限不会覆盖挂载内容。实现与回归入口见[权限决策](../develop-guides/decisions/implemented/2026-10-17-container-storage-permissions.md)。

需要自托管 MinerU 时，再启用 `all` profile；云端与自托管服务配置见[文档处理与 OCR](./document-processing.md)：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml --profile all up -d --build
```

`app-init` 以 UID/GID 1000 运行，等待 PostgreSQL 健康与 `storage-init` 成功后，在数据库锁内初始化空库。当前数据库基线为 business 8 / knowledge 2，包含应用表、索引、约束和 LangGraph checkpoint 表。正式 `v0.8.0` 的基线为 business 2 / knowledge 2。已有库与镜像版本匹配时跳过建表。旧库按已登记的版本离线升级，版本不匹配时初始化器拒绝启动。随后同步系统配置定义、内置模型供应商、Agent、MCP 和 Skill 来源文件，API 与 worker 等待全部步骤成功。已有数据按[数据库与文件目录](#_3-数据库与文件目录)的规程离线升级。历史编号重置的背景见[版本 1 基线决定](../develop-guides/decisions/implemented/2026-10-19-schema-baseline-one.md)。

### 可选启用 Assistant

Assistant 默认关闭。部署方在环境文件中设置 `YUXI_ASSISTANT_ENABLED=true`，并重新创建 API 和 worker 后，左侧导航会显示“助理”，进入管理页时打开助理主对话。超级管理员在系统设置的 Options 中选择“Assistant 模型”；该值用于新建会话或尚未选择模型的主会话首次输入，不覆盖已有会话模型。实际选用的模型不可用时，用户仍可创建助理和查看对话，但不能提交新的工作。专用默认值不回退到普通默认对话模型。

部署目标版本时，已有库需要达到 business 8 / knowledge 2。升级入口见[助理结构迁移](#助理结构迁移)。

每位用户拥有一个助理和固定主对话，工作记录位于个人空间 `agents/assistant`。资料编辑同步主会话名称和个性化说明，已接收输入保留原快照。助理默认选择部署目录中的插件，运行时按用户权限筛选并按需加载。工作材料以及日报和 Dreaming 的前端计划建议见[助理工作区](../mechanisms/assistant-memory.md)。具体工作委派给普通智能体的独立根会话，默认使用独立工作目录，进度、结果和失败可从完整轨迹查看。预约和回报见[会话唤醒](../mechanisms/session-wakeups.md)。

关闭功能时，先等待正在执行的任务结束，再把环境值改为 `false` 并重新创建 API 和 worker。助理页面、发现及初始化接口不可用，执行 Backend 不再注册，唤醒和收件停止，其他智能体的计划继续运行。已有数据、预约和事件保留。会话历史仍按用户与 APP 作用域读取，遗留执行因 Backend 不可用而明确失败。收件与投递见[助理事件收件箱](../mechanisms/assistant-inbox.md)。

#### 运行 GitHub Inbox trigger

个人助理创建后，部署方可为该用户启动独立轮询进程。它每 15 分钟检查一次指定仓库（默认 `xerrors/Yuxi`），包括两次检查之间已关闭的 issue 和 PR。首次成功检查只记录基线。在生产仓库根目录执行以下命令。填入目标用户 UID，以及该部署实际使用的 `YUXI_STATE_DIR` 绝对路径，未自定义时为本仓库下的 `docker/volumes`。使用自定义环境文件或 Compose 叠加配置时，沿用启动该部署的参数。

```bash
trigger_state_dir='<本部署状态目录的绝对路径>/github-trigger'
sudo install -d -m 0700 -o 1000 -g 1000 "$trigger_state_dir"
trigger_id=$(docker compose --env-file .env.prod -f docker-compose.prod.yml --profile container run -d --no-deps \
  -v "$trigger_state_dir:/trigger-state" \
  app-init python -m yuxi.modules.assistant.services.github_inbox \
  --uid '<助理用户 UID>' --repo '<owner/name>' --state-file /trigger-state/cursor.sqlite3)
docker update --restart unless-stopped "$trigger_id"
docker logs --tail 20 "$trigger_id"
```

更换仓库会建立独立基线，切回原仓库会从已保存的游标继续。空仓库的基线为零；验证时先确认日志显示“已建立基线”，再创建测试 issue。

需要接收仓库后续讨论时，在上述命令的 `--state-file` 参数后追加 `--comments`。程序通过 `issues/comments` 接收整个仓库的 issue 评论和 PR「Conversation」页发表的顶层评论，包括已有条目上的新评论。程序先检查新建条目，再检查评论，整轮结束后等待 15 分钟。大量积压或 GitHub 限流会延后下一轮检查。PR 行内评审评论和评审结论均在采集范围之外。首次成功查询为评论建立独立基线；沿用原游标文件时，新建条目的进度继续有效。

该命令复用 `app-init` 的镜像和数据库连接配置，容器直接运行 GitHub 轮询程序。检查轮询进度时运行 `docker logs --timestamps --tail 20 "$trigger_id"`。新游标的首次成功检查显示“已建立基线”，后续成功检查显示“已扫描”和游标。

公开仓库支持匿名读取。需要提高 GitHub 请求额度时，可在启动前设置只读 `GITHUB_TOKEN` 并给 `docker compose run` 增加 `-e GITHUB_TOKEN`。游标目录只供 trigger 使用，应随部署保留。记录 `docker update` 返回的容器 ID，日后用 `docker stop <容器ID>` 和 `docker start <容器ID>` 停止、恢复该实例。提交收件后才推进游标，重试保留首次收件内容。在助理侧栏的[助理收件箱](../mechanisms/assistant-inbox.md)核对收件及其处理状态。打开来信可查看正文和处理轨迹。

trigger 使用启动时的镜像和配置。关闭 Assistant 或进行数据库停写升级前，先停止该部署的 trigger。更换镜像或配置后，待目标服务就绪，再按上述命令用原游标目录创建新容器。已有实例若使用其他游标目录，重建时将 `trigger_state_dir` 指向该目录，以便从上次扫描处继续。

### 可选关闭知识库

知识库默认开启。需要停用知识库时，在同一项目叠加关闭配置；PostgreSQL、Redis、MinIO、代码和数据保持原位：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml -f docker-compose.no-knowledge.yml up -d --no-build
```

开发环境使用 `docker compose -f docker-compose.yml -f docker-compose.no-knowledge.yml up -d`。关闭配置将 Milvus、etcd、Neo4j 的副本数设为 0，并为 API、worker 和初始化器设置 `YUXI_KNOWLEDGE_ENABLED=false`。同项目已有的三个容器也会停止，无需删除数据卷。切换前停止提交知识库任务，并等待正在执行的任务结束；意外中断的任务仍按已有租约恢复规则收敛，尚未执行的知识库任务和投影清理意图保留，重新开启后继续处理。

关闭时，API 不初始化知识库执行器，不注册知识库管理、图谱、评估、公开知识库与 `/api/mcp` 路由；这些路径返回 404。系统能力发现报告知识库不可用。智能体配置和会话提及中隐藏知识库插件，Agent 的既有选择、MCP 配置和 Skill 定义仍保留。运行时不向 Agent 提供知识库工具，普通对话不依赖知识库后端。初始化器仍建立、校验原有两域 Schema 并同步内置内容，不清理知识库记录。

重新开启时使用原有完整命令，不叠加关闭配置：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

确认环境文件中的 `YUXI_KNOWLEDGE_ENABLED` 为 `true` 或未设置，然后检查就绪状态并检索已有文档。该开关不是热切换；修改后需要重新创建 API 和 worker。仅设置环境开关不会停止存储容器，停启本地容器应使用上面的 Compose 叠加配置。

API 与 worker 必须共享持久化的 `JWT_SECRET_KEY` 和 `YUXI_INSTANCE_ID`，用于内部 MCP 短期用户委托。启用 Knowledge 时，两种进程在连接数据库前校验显式委托配置，不使用各进程临时生成的身份；worker 还会在派发知识任务前连接已有知识库后端与 Neo4j，因此完整部署必须启动 Milvus、etcd 和 Neo4j。Knowledge 是平台自有服务，容器内 MCP 地址固定为 `http://api:5050/api/mcp`，不提供环境变量覆盖；直接在宿主运行后端时无法访问该容器内地址，知识工具与引用读取需要在容器拓扑内执行。

### 共享内容更新与失败重试

应用初始化每次部署都需要执行；当前 Schema 不变也会同步内置内容。系统配置值、Agent 名称与配置、供应商凭据与地址、MCP 和 Skill 启用状态按各业务域规则保留；代码拥有的定义和内置 Skill 文件按当前镜像刷新。初始化只挂载 Skill 来源目录，不访问用户工作区或 Milvus 数据。

涉及数据库版本变化时，先按[数据库升级步骤](#_3-数据库与文件目录)排空命令并备份。更新镜像或内置定义后，在没有活动任务时停止 API、worker 和 Runner，再运行应用初始化并启动消费者。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml stop api worker sandbox-runner
docker compose --env-file .env.prod -f docker-compose.prod.yml up --no-deps --force-recreate --exit-code-from app-init app-init
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-build
```

上述更新步骤要求 PostgreSQL 已健康、`storage-init` 已成功且目标镜像已构建或拉取。每条命令成功后再执行下一条。初始化失败时查看 `docker compose --env-file .env.prod -f docker-compose.prod.yml logs app-init`，修正问题后重跑；不要直接启动消费者绕过失败。新空库建表失败会清理该初始化器的半成品；共享内容同步失败保留已完成步骤和已有数据，通过幂等重跑完成剩余内容。多个阶段包含独立事务和文件操作，不承诺整体原子回滚。

API 和 worker 在各自进程内继续校验密钥及 Schema，创建连接、缓存并检查运行依赖。外部模型 Token 与可选集成按实际启用和使用验证，不要求所有供应商配置齐全。职责与验证见[应用初始化决策](../develop-guides/decisions/implemented/2026-10-18-app-initialization.md)。

## 3. 数据库与文件目录

当前基线为 business 8 / knowledge 2。已有部署需要短暂停机。维护前核对旧部署的发行标签和 PostgreSQL 版本记录。

```sql
SELECT domain, version FROM yuxi_schema_migrations ORDER BY domain;
```

停止接收新请求和定时触发，用旧版完成或取消未结束的任务和[旧协作工具调用](#切换会话协作插件)，排空待消费的 Input 和沙盒命令。等待旧 Runner 完成清理。Cube 部署还须让现有 VM 休眠，Container 部署须确认旧 Run 容器已回收。

仅从 business 2 升级时，在旧版数据库确认下面的计数为零，再停止旧版。离线升级时会在事务内再次检查。若仍有占用，请让旧版完成清理后重试，不要删除记录或手工更改状态。

```sql
SELECT count(*) FROM sandbox_commands;
```

停止写入并执行[冷备规程](#停机备份与恢复演练)的第 1 至 3 步。备份完成后保持 Web、API、worker 和 Runner 停机，单独启动原 PostgreSQL 并等待健康。Compose 命令沿用该实例的环境文件、项目名和叠加配置。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --wait postgres
```

已有 business 3、4、5、6 或 7 / knowledge 2 的库，备份后直接跳到[助理结构迁移](#助理结构迁移)。正式 `v0.8.0`（business 2 / knowledge 2）先执行插件迁移。保留原工作区和 Skill 挂载，用目标 API 镜像导出、审阅并应用[升级计划](../agents/skills-management.md#从运行依赖升级)。`apply` 在同一事务完成插件配置转换和业务表结构升级。回读 business 3 / knowledge 2 后，保持停写，继续执行[助理结构迁移](#助理结构迁移)。已有 VM 保留原实例与代次，默认无需外部休眠检查。新旧版本的 API、Worker 和 Runner 不能混跑。

按[迁移后恢复服务](#迁移后恢复服务)启动目标版本。接流量前核对 business 8 / knowledge 2，确认原会话可访问。使用 Cube 时还要核对已有 VM 的实例标识和代次。空库直接运行目标版本的 `app-init`。其他版本按匹配标签的规程和成套备份单独处理。回退需恢复旧代码、数据库和同一停写时点的文件。

应用不写入身份操作日志，初始 Schema 不创建 `operation_logs` 表。

默认执行环境由 Container runner 提供，会话容器空闲到期后回收并保留工作文件。选择 Cube 时，节点准备与 Workspace、Skills 共享目录要求见[沙盒配置与运维](./sandbox-operations.md)。

### 切换会话协作插件

用旧版完成或取消仍有旧协作工具调用的轮次。检查停在 `wait_inputs`、`wait_sessions` 或旧版 `wait(target=...)` 的轮次，以及同一批工具里还有旧协作调用待执行的轮次。旧收件箱中仍有需要处理的定向消息时，请在旧版运行收件会话并确认已处理。新版保留旧收件箱表，停止读取和写入，不会把旧消息重新排队。

从 v0.8.0 升级会删除协作名称和路径列。协作会话缺少标题时沿用原名称。自定义提示词中的 `create_session(name=...)` 请改用 `title`，发送、等待和取消请使用 `thread_id`，移除路径参数。已有会话沿用保存的协作插件选择。需要主动协作时，请按[会话协作说明](../agents/session-cooperation.md#启用会话协作)选择插件并新建会话。

### 切换 MCP 工具命名版本

工具命名切换不修改表结构、历史消息或个人凭据，不需要数据迁移。新版拒绝执行缺少逐调用来源记录的旧等待调用，并返回工具错误供模型重新选择；已完成对话可在原线程续聊。回滚前须关闭提交入口、暂停定时触发，用当前版本完成或正常取消所有未结束的 Turn，再停止全部 API 和 worker 切换镜像；旧版不识别来源记录，不能安全恢复新版等待点。

### 个人空间用量

个人空间默认软配额为 10 GiB，可在 API 与 worker 的部署环境中统一设置正整数 `WORKSPACE_QUOTA_BYTES`。非法额度会阻止 API 和 worker 启动。worker 每五分钟统计有待处理变更的个人空间，按宿主目录的已分配块更新用量。用户写入工作区和沙盒创建、唤醒都触发登记。活跃沙盒持续统计，Cube VM 休眠或容器回收后，下一次成功统计结束本轮观察。达到额度后暂停新的文件上传和用户任务启动。一次获准的上传或运行中的任务都可能使实际用量超过额度。清理后，下一次成功统计低于额度即可恢复。

已有用量快照保留，休眠用户首次在应用内写入或唤醒沙盒后刷新。直接从宿主增删文件的运维操作也可通过这些应用内入口触发重新计量。

在个人空间侧栏点击或悬停用量说明图标，可查看最近一次统计是否失败。当前用户的 `GET /api/workspace/usage` 同时返回 `measurement_failed`、成功计量的 `used_bytes` 与 `measured_at`。worker 继续采用上次成功的用量判定准入，首次成功前允许写入。目录统计使用 worker 镜像的 GNU `du` 与容器的 `/proc`。持续失败时检查这两个依赖、用户目录的读取权限、挂载和超时日志。修复后在下一次巡检确认失败标志清除、统计时间已更新。

### 沙盒数据库与密钥

每套部署运行一个 `sandbox-runner`。API 和 Worker 通过 `SANDBOX_RUNNER_URL` 访问它，默认地址为 `http://sandbox-runner:8090`。两种后端都需要独立的随机 `SANDBOX_RUNNER_TOKEN`，由 API、Worker 和 Runner 共享。Runner 只在受信内网提供服务，令牌泄露会允许调用内部沙盒操作。

升级时重新运行初始化脚本，补齐令牌和内置 PostgreSQL 所需的 `SANDBOX_POSTGRES_PASSWORD`。手动配置可分别用 `openssl rand -hex 32` 生成。保留原 `YUXI_ENCRYPTION_KEY` 供 API 和 Worker 读取已有 OAuth 凭据。

内置 PostgreSQL 的 `app-init` 创建专用登录角色 `yuxi_sandbox` 并根据所选后端更新权限。切换到 Container 时撤销 Cube 专用授权。更换已有密码时同步轮换数据库角色密码。外部库请设置 `SANDBOX_POSTGRES_URL`，按下节授权。

Runner 从 PostgreSQL 接手已提交的对话命令，`SANDBOX_COMMAND_MAX_JOBS` 默认 16。Compose 容器健康检查、API 沙盒就绪检查和 Worker 登记新命令前的检查都通过认证的 `GET /v1/ready`。Runner 依据本进程最近的命令轮询、数据库授权和执行后端检查返回就绪状态。通过 `docker compose ps sandbox-runner` 查看结果，无需复制令牌。Runner 不连接 Redis。

内置 Redis 使用单独的 Compose 网络，只向可信应用服务和宿主回环开放。外部 Redis 需限制网络访问和写入权限，仅允许可信应用连接。

### 迁移后恢复服务

1. 构建或拉取新版镜像，保持 API、Worker 和 Runner 停机。先运行 `storage-init`，再按[共享内容更新](#共享内容更新与失败重试)运行 `app-init`。两种后端的初始化都会安装或更新计划检查授权函数。
2. 仅使用外部 PostgreSQL 时，请管理员按下表更新专用角色。Runner 与应用须连接同一数据库和业务 Schema。应用角色需要更新业务表结构、在该 Schema 创建函数、读取 `background_jobs` 和 `scheduled_agent_runs`，重跑时须拥有已安装的授权函数。使用内置库可直接进行第 3 步。
3. Container 部署按[远程 Skill 获取](./container-sandbox.md#远程-skill-获取)核对沙盒镜像及其 digest。Cube 部署按[节点配置](./sandbox-operations.md#原生执行节点)核对节点地址和模板。启动 API、Worker 和 Runner。核对 Runner 的容器健康状态、API 的 `/api/system/ready`、已有会话和知识访问后接流量。

外部数据库的授权范围以 [Runner 授权脚本](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/migrations/sandbox_role.py) 中的 `GRANT` 和 `REVOKE` 为准。按部署替换角色名，并撤销旧版多余的整表权限。

| 对象 | Runner 权限 |
|---|---|
| 业务 Schema 和 `yuxi_schedule_check_owner(text, text, text)` | Schema 的 `USAGE` 和函数的 `EXECUTE` |
| `agent_envs`、`agent_runs` | 读取用户运行环境和活动 Run 的指定列 |
| `sandbox_executions` | 查询、删除和按列插入、更新执行记录 |
| `session_commands` | 按列读取命令和 Workdir，更新输出及游标，撤销旧版整表读取 |
| 仅 Cube | 对 `user_sandboxes` 执行查询、插入和更新，额外读取 `agent_runs` 的 `worker_id` 和 `lease_expires_at` |

### 助理结构迁移

已有 business 7 / knowledge 2 的库只需执行最后一步站内信往来迁移。已有 business 6 / knowledge 2 的库从站内信发件身份迁移开始。已有 business 5 / knowledge 2 的库从协作迁移开始。已有 business 4 / knowledge 2 的库从渠道迁移开始。正式 business 3 / knowledge 2 先升级到 business 4 / knowledge 2。先完成[停写和备份](#_3-数据库与文件目录)。迁移补齐助理登记、收件、唤醒结构，并保留既有计划任务、会话与用户工作区文件。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps --entrypoint python api -m yuxi.migrations.business_v4
```

确认 business 4 / knowledge 2 并保持停写、备份后，用目标镜像增加渠道绑定、来信路由、预约关联和回复队列。关闭 Assistant 的部署同样需要迁移。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps --entrypoint python api -m yuxi.migrations.business_v5
```

确认 business 5 / knowledge 2 后继续保持停写，执行协作迁移。此步骤新增渠道交付状态和委派回报类型，保留已有回信及其重试进度。缺少交付记录的历史飞书消息显示送达状态未知。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps --entrypoint python api -m yuxi.migrations.business_v6
```

确认 business 6 / knowledge 2 后继续保持停写，执行站内信迁移。该步骤为收件箱增加两个可空字段，保存站内信发件时的账号和显示名。旧信保留原样，关闭助理的部署也需要升级。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps --entrypoint python api -m yuxi.migrations.business_v7
```

确认 business 7 / knowledge 2 后继续保持停写，执行站内信往来迁移。该步骤增加两个可空的引用字段及发件和往来索引，保留旧信原文，不推断旧信之间的关系。关闭助理的部署也需要升级。升级后旧版程序无法直接连接新库。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml run --rm --no-deps --entrypoint python api -m yuxi.migrations.business_v8
```

回读 business 8 / knowledge 2 后，按[迁移后恢复服务](#迁移后恢复服务)启动目标版本。已登记 business 8 的库重复执行往来迁移只做校验。API 和 worker 必须共用持久的 `YUXI_ENCRYPTION_KEY`，接入步骤见[飞书机器人私聊](../mechanisms/assistant-inbox.md#飞书机器人私聊)。标注为其他版本的库（包括中间开发版本）会被显式拒绝，需按成套备份单独处理。空库由目标版本直接初始化。

### 检查 PostgreSQL 会话时区

Compose 自带的 PostgreSQL 默认使用 UTC，包括数据库日志。用新 Compose 配置启动 PostgreSQL 容器后，即使保留原数据卷，没有显式时区覆盖的新连接也会继承 UTC。不需要对每个旧库执行 `ALTER DATABASE`，也不需要迁移已存的时间戳。若 `POSTGRES_URL` 指向外部 PostgreSQL，Compose 不会改变外部实例的默认设置。

使用应用实际连接的角色、数据库和连接参数检查会话时区。下面的命令在生产 Compose 的 API 容器中使用现有 `POSTGRES_URL`，不打印连接串，也不修改数据库。若某个使用方在连接后另设时区，也要在其实际会话中执行 `SHOW TimeZone`。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  exec -T api uv run --no-sync --no-dev python - <<'PYTHON'
import asyncio
import os

from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine

async def main():
    engine = create_async_engine(os.environ["POSTGRES_URL"])
    try:
        async with engine.connect() as connection:
            role, database, source = (await connection.execute(text(
                "SELECT session_user, current_database(), source "
                "FROM pg_settings WHERE name = 'TimeZone'"
            ))).one()
            timezone = (await connection.execute(text("SHOW TimeZone"))).scalar_one()
            print(f"role={role}, database={database}, timezone={timezone}, source={source}")
    finally:
        await engine.dispose()

asyncio.run(main())
PYTHON
```

若时区是 `UTC`，无需操作。否则按 `source` 查原因：

- `database`、`user` 或 `database user`：在 [`pg_db_role_setting`](https://www.postgresql.org/docs/16/catalog-pg-db-role-setting.html) 中核对数据库、角色或两者组合。确认影响范围后，只移除对应的设置（`ALTER DATABASE … RESET TimeZone`、`ALTER ROLE … RESET TimeZone` 或 `ALTER ROLE … IN DATABASE … RESET TimeZone`）。不要批量修改其他数据库或角色。
- `client` 或 `session`：检查对应连接参数或连接后的 `SET TimeZone`，不要改数据库默认值。若未发现覆盖，检查 PostgreSQL 实例默认时区。

修正后让相关连接池重新建连，再验证 `SHOW TimeZone`。这些步骤不修复过去写错的时间；如有此类数据，需单独核查。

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

- `/api/system/health` 只表示 API 进程存活；
- `/api/system/ready` 表示启动完成、PostgreSQL/Redis 可用，并且兼容 worker 正在提供健康租约。沙盒不可用时，API 仍可就绪，并在 `components.sandbox` 中报告降级。

worker 的 Compose 健康检查通过 `python -m yuxi.workers.health` 轻量读取 `REDIS_URL` 中的 ARQ 心跳，不加载业务执行依赖。心跳缺失、过期、没有 TTL、TTL 超过约定上界或 Redis 连接失败时检查失败。该心跳表达共享队列的消费健康，多副本部署不能用它判断单个 worker 进程是否失活。

就绪接口返回 `ready` 后，再用浏览器完成登录和一次真实对话。健康或就绪状态不能证明知识库、模型、沙盒或外部服务的业务链路正确。

公开头像和智能体图片通过同源 `/minio/public/...` 只读代理访问。不要把 MinIO 的 9000 对象 API 或 9001 控制台暴露到公网；知识库等私有 bucket 不经过该代理。需要单独的静态资源域名时，设置 `MINIO_PUBLIC_URL`，并在域名侧保持同样的只读限制。

## 开发环境端口与入口

开发 Compose 发布到宿主机的端口如下；生产 Compose 对外提供 Web 80 入口，同时将 API 与存储维护端口绑定到宿主 `127.0.0.1`。浏览器、CLI 和外部系统通过 Web 同源代理访问 API 与公开图片，无需开放这些维护端口。生产默认端口由 [docker-compose.prod.yml](https://github.com/xerrors/Yuxi/blob/main/docker-compose.prod.yml) 拥有。

| 端口 | 服务 | 用途 |
| --- | --- | --- |
| 5173 | Web | 开发 Web 界面 |
| 18765 | aBridge | 个人设备服务，仅绑定回环地址 |
| 5050 | API | API 和 Swagger 文档 |
| runner 8090（容器内网） | sandbox-runner | 两种沙盒共用的内部接口，仅 API 和 Worker 访问 |
| Cube 私网控制面/代理 | 专用 Linux/KVM 节点 | 显式选择 Cube 时由部署提供 |
| 7474 / 7687 | Neo4j | HTTP 管理界面 / Bolt |
| 9000 / 9001 | MinIO | 对象 API / 管理控制台 |
| 19530 / 9091 | Milvus | gRPC / 健康检查 |
| 5432 | PostgreSQL | 本机数据库维护 |
| 6379 | Redis | 本机缓存和队列维护 |

`all` profile 提供可选的 `mineru-api`（30001，4.1 Tasks 接口），不包含 PaddleX。etcd 只在 Compose 网络内供 Milvus 使用，没有发布到宿主机。

PostgreSQL、Redis、MinIO、Milvus 和 Neo4j 的端口只绑定 `127.0.0.1`，不要把它们暴露到公网；Web 与 API 发布到所有接口。各端口可用环境变量覆盖（`YUXI_FRONTEND_PORT`、`YUXI_API_PORT`、`YUXI_NEO4J_HTTP_PORT`、`YUXI_MINIO_API_PORT`、`YUXI_MILVUS_PORT`、`YUXI_POSTGRES_PORT`、`YUXI_REDIS_PORT`），完整映射以 [docker-compose.yml](https://github.com/xerrors/Yuxi/blob/main/docker-compose.yml) 为准。

常用入口：Web <http://localhost:5173>，API 文档 <http://localhost:5050/docs>，Neo4j <http://localhost:7474>。用户执行环境状态在“设置 → Agent 环境”查看；health 与 ready 接口的语义见上方「验证部署」。

## 跨域（CORS）

使用[沙盒浏览器](./sandbox-operations.md#打开沙盒浏览器)时，即使前端与 API 同源，也要在 `YUXI_PUBLIC_URL` 或 `YUXI_CORS_ORIGINS` 中明确配置前端来源。WebSocket 握手不接受通配符。

生产环境不会默认允许浏览器跨域请求：

```dotenv
YUXI_CORS_ORIGINS=https://frontend.example.com
```

多个来源用逗号分隔：

```dotenv
YUXI_CORS_ORIGINS=https://a.example.com,https://b.example.com
```

普通 HTTP 请求在前端与 API 同源时可留空。设置为 `*` 会关闭 CORS credentials 支持，依赖跨域 Cookie 的请求无法携带该登录状态。生产浏览器入口应列出明确来源。开发环境在 `YUXI_ENV=development` 且未设置该变量时，默认允许 `http://localhost:5173` 和 `http://127.0.0.1:5173`。生产环境不会采用这个默认值。修改环境文件后重新创建 API 容器。

## 维护与故障排查

### 查看日志

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml logs --tail=200 api worker
docker compose --env-file .env.prod -f docker-compose.prod.yml logs -f api worker
```

### PostgreSQL 共享内存配额

开发与生产 Compose 为 PostgreSQL 配置 `shm_size: 1g`，这是 `/dev/shm` 的使用上限，不是启动时预占内存。并行查询共享内存不足时，可能出现 `could not resize shared memory segment ... No space left on device`；该错误不等同于数据盘已满。

已有部署修改该配置后需要重建 PostgreSQL 容器，`restart` 不会更新配额。重建会中断 API 与 worker 的数据库连接；在维护窗口停止接收任务、等待活动 Run 和后台作业收敛后执行：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --no-deps --force-recreate postgres
docker compose --env-file .env.prod -f docker-compose.prod.yml exec postgres df -h /dev/shm
```

确认 `/dev/shm` 容量为 1.0G、PostgreSQL 健康且 `/api/system/ready` 恢复后，再开放入口。开发环境使用同样的服务命令并去掉生产配置参数。

### Redis 重建后恢复 worker

ARQ worker 不会在 Redis 容器重建后自动恢复连接。重建 Redis 后重启 worker：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d redis
docker compose --env-file .env.prod -f docker-compose.prod.yml restart worker
```

再次检查 `/api/system/ready`，确认 worker 健康租约恢复。

### 停机备份与恢复演练

本节适用于同一版本、同一组组件版本的整套状态恢复。备份必须同时包含 PostgreSQL、MinIO、Milvus/etcd、Neo4j、Redis、用户 Workspace、Skills 来源及投影，并单独安全保存环境文件、两个应用安全密钥和镜像版本或 digest。Container 的 Home 与临时软件在容器回收后清除。显式选择 Cube 时，应用目录不包含节点磁盘和 VM Home；需要保留用户安装的软件与配置时，按[沙盒运维](./sandbox-operations.md#运维与验证)另行备份节点，保留实例身份与原挂载路径。

1. 关闭外部入口，暂停定时任务的触发来源。若启用了 GitHub Inbox trigger，逐个记录容器 ID、目标 UID、仓库、是否开启 `--comments`、游标文件名和实际宿主目录，停止这些容器。等待正在执行的 Run、待派发 Input、后台作业和沙盒命令收敛；受暂停或审批阻挡的 Inbox 记录随 PostgreSQL 备份。确认用户 VM 已空闲，按执行节点的停机规程保存节点状态。
2. 停止 Web、API、worker、Runner 和 aBridge，再停止全部本次部署的存储服务。不要复制仍在写入的 PostgreSQL、etcd、Neo4j 或对象目录。
3. 对配置中的实际状态目录执行冷备份，保留数字属主、文件模式、符号链接和必要的扩展属性；外置共享目录或符号链接目标必须独立纳入同一批备份。同步备份 Compose 项目的 `abridge-data`、`abridge-identity`、`abridge-client`、`abridge-admin` 和 `abridge-host` 命名卷。旧部署若通过 `YUXI_OIDC_PROVIDER_PRIVATE_KEY_FILE` 挂载私钥，还须单独备份该文件。
4. 把备份解到新的空目录，核对文件摘要与数字属主。在首次启动 `identity-init` 前恢复目标项目的命名卷和原有密钥，否则空卷会生成新凭据。所有 bind mount、节点共享路径和实例身份必须与恢复方案一致，不能让新旧实例同时写同一目录。
5. 用相同镜像启动存储、`identity-init`、aBridge、`app-init`、Runner、API、worker 和 Web。核对 aBridge 登录和原有设备授权。核对 Schema、readiness、原用户登录、会话最终结果、反馈、知识文件正文与检索、原始对象字节、图谱及用户文件；再提交一条新对话，确认恢复后的写入链路可用。
6. 演练期间让恢复实例的 GitHub 订阅保持停用，核对游标文件摘要与备份一致。正式恢复或切换时，确认原订阅已停、目标实例就绪，按记录的 UID、仓库、评论选项和文件名重建一次 trigger。启动命令使用恢复实例的 Compose 项目与环境文件，游标挂载指向解出的目录。检查每个已启用来源的首次成功日志应为“已扫描”，有新条目时在目标用户的助理收件箱中核对原链接。命令见[运行 GitHub Inbox trigger](#运行-github-inbox-trigger)。

以下示例只处理本地状态目录和环境文件。命名卷与外置私钥位于 `STATE_DIR` 之外，需按上面的步骤另行备份和恢复。按现场环境设置绝对路径；环境文件含凭据，备份目录只允许运维身份读取。

```bash
STATE_DIR=/absolute/path/to/yuxi-state
BACKUP_DIR=/absolute/path/to/backup
RESTORE_DIR=/absolute/path/to/empty-restore-state

# 若启用了 trigger，对每个记录的容器执行一次，再等待已接收的工作收敛。
# docker stop '<原 trigger 容器 ID>'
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

### 轮换历史默认凭据

轮换前先排空任务并停止 API、worker。PostgreSQL 和 Neo4j 的账号密码已持久化，请先使用对应服务的管理流程修改，再更新 `.env.prod`。密码通过安全渠道输入，避免进入命令历史、日志或文档。

PostgreSQL 可以在数据库容器内使用交互式命令修改，避免新密码出现在 shell 历史和进程参数中：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  exec postgres psql -U postgres -d yuxi -c '\password postgres'
```

Neo4j 使用 `cypher-shell` 的当前用户密码修改流程。MinIO 从 Compose 注入的 `MINIO_ACCESS_KEY`、`MINIO_SECRET_KEY` 读取根凭据。轮换时停止 Milvus，把新值写入 `.env.prod`，再重建 MinIO、Milvus、API 和 worker。下面的命令适用于三类凭据同时轮换。[MinIO 根凭据配置](https://github.com/minio/minio/blob/RELEASE.2024-12-18T13-15-44Z/docs/config/README.md#credentials)

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml \
  up -d --force-recreate postgres graph minio milvus api worker
```

最后验证新凭据可用、旧凭据被拒绝。MinIO 可从装有 `mc` 的运维客户端认证并回读既有对象。再通过应用下载既有知识原件、检索已有知识库，分别检查 API 的对象读取和 Milvus 的检索。API/worker 的 `API_KEY_DERIVATION_SECRET` 保持为持久、独立且至少 32 个字符的值。

### 常用检查顺序

1. `docker compose ps`：确认 Schema 初始化成功、API 与 worker 在运行。
2. `docker compose logs`：从最先失败的服务开始看，不只看最后一条 API 错误。
3. `/api/system/ready`：确认接流量前置条件。
4. 真实登录、对话和文件操作：确认业务链路。
5. 知识库、OCR、Langfuse 等可选能力：单独检查其配置和外部服务。

### Milvus 3 全新部署

Milvus 3.0.2 与 PyMilvus 3.0.2 配套部署，知识库与图向量通过 `MILVUS_DB` 使用同一个数据库，默认 `yuxi`。Compose 使用 Woodpecker 的对象存储模式，MinIO 固定到支持条件写入的版本；`storage-init` 在 API、worker 和 Milvus 启动前设置各自绑定目录的 UID/GID，初始化失败会阻止启动。

允许丢弃全部数据时，停掉当前 Compose project，在对应环境文件中把 `YUXI_STATE_DIR` 指向一个新的空目录，例如 `/srv/yuxi/state-milvus3`，然后重新构建并启动完整拓扑。开发使用 `docker-compose.yml`，生产使用本页的 `.env.prod` 与 `docker-compose.prod.yml`。新目录同时重置 PostgreSQL、对象存储、图谱、工作区及向量索引；需要重新初始化管理员、模型供应商和知识库，再上传、解析、索引文档。不要把旧的 PostgreSQL 文件记录与空的 Milvus 索引混用。

检查 `storage-init` 和 `app-init` 已成功退出，并确认 `/api/system/ready` 返回就绪。再按[知识库教程](../intro/knowledge-base.md#_3-验证检索)确认文件为 `indexed`，三个检索模式返回目标文件的片段。集合的模型或 schema 不匹配时会显式报错，查询不会自动删除集合；需要修正部署状态并重新建立知识库。

## 第三方组件和许可证

Yuxi 本体使用 MIT License。Compose 依赖以独立进程运行，Yuxi 通过公开协议访问它们；第三方组件的许可证不会因为使用 Compose 就变成 MIT。

当前 Compose 引用的主要组件如下。表中的版本是镜像 tag；只有明确写死的 tag 才能提供对应的版本预期，`postgres:16` 仍可能随重新拉取而变化：

| 组件 | 镜像引用 | 许可证 |
| --- | --- | --- |
| Neo4j Community | `neo4j:5.26.29` | GPL-3.0-only |
| MinIO | 本地构建：`<项目名>-minio:RELEASE.2024-12-18T13-15-44Z`（`docker/minio/Dockerfile`；项目名取 `COMPOSE_PROJECT_NAME`，默认 `yuxi`） | AGPL-3.0 |
| Milvus | `milvusdb/milvus:v3.0.2` | Apache-2.0 |
| etcd | `quay.io/coreos/etcd:v3.5.25` | Apache-2.0 |
| PostgreSQL | `postgres:16` | PostgreSQL License |
| Redis | `redis:7.4.10-alpine` | RSALv2 / SSPLv1（均非 OSI 许可证） |
| MinerU（可选） | 本地构建：`<项目名>-mineru:4.1.3`，vLLM 基础镜像 `v0.21.0` | 以 `docker/mineru.Dockerfile` 与上游许可证为准 |

Compose 按 `docker/minio/Dockerfile` 构建 MinIO 镜像，从官方 GitHub Release 下载对应架构的固定版本二进制并校验 SHA-256。镜像包含运行服务和健康检查所需的文件。选择仓库内构建的原因见[MinIO 镜像构建决策](../develop-guides/decisions/archived/2026-09-26-minio-image-self-built.md)。

这张表只覆盖 Compose 的主要镜像本体，不是完整的软件物料清单，也不承诺 `latest` 镜像的内容固定。镜像还可能包含各自的基础系统和传递依赖，离线交付前要按实际 digest 核对许可证、版权声明和对应源码。

如果向第三方再分发包含 GPL/AGPL 软件的镜像，需要保留许可证文本和上游声明，并按对应许可证第 6 节提供匹配的完整对应源码或有效的书面源码要约。通过网络提供服务、修改 AGPL 组件或把组件集成进同一程序时，义务可能不同，不能只附一个上游链接就视为完成。

商业部署可以评估 Neo4j Enterprise、MinIO 商业订阅或其他兼容替代品，但这会带来新的协议、迁移和运维条件。

需要 Neo4j 企业版功能或商业支持时，用 Compose override 同时替换图谱服务镜像并注入许可确认；只把变量写进 `.env.prod` 不会生效，因为 `graph` 服务使用显式 `environment` 列表。请自行新建 `docker-compose.enterprise.yml`：

```yaml
services:
  graph:
    image: neo4j:5.26.29-enterprise
    environment:
      NEO4J_ACCEPT_LICENSE_AGREEMENT: "yes"
```

启动或重建图谱服务时合并该文件，并先验证合并后的配置可解析：

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml -f docker-compose.enterprise.yml config --quiet
docker compose --env-file .env.prod -f docker-compose.prod.yml -f docker-compose.enterprise.yml up -d graph
docker compose --env-file .env.prod -f docker-compose.prod.yml -f docker-compose.enterprise.yml logs --tail=100 graph
```

同时按 Neo4j 官方订阅协议确认许可范围；设置该变量表示部署方接受 Neo4j 商业许可，许可获取与合规由部署方负责。替换镜像不会自动迁移或改变现有数据卷。以上是工程侧边界，不构成法律意见；再分发、修改组件或对外托管前请让法务按具体版本和交付方式确认。

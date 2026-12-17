# 并行开发环境

一台机器上要跑多套 Yuxi 开发环境时使用本页；只跑一套时按[快速开始](../intro/quick-start.md)初始化并启动。

## 什么时候需要独立槽位

只读代码不创建槽位。只跑一套且分支兼容时用默认槽位（项目名 `yuxi`，数据目录 `./docker/volumes`）。两套服务同时运行时新建槽位；Schema 不兼容时新建槽位并用空数据目录。分支兼容且原服务已停止时，`docker compose down` 后复用同一槽位。

每个槽位用独立代码目录（克隆或工作树）和自己的 `.env`。生产环境用独立配置和数据，禁止复制生产凭据。

## 一个槽位要隔离什么

`COMPOSE_PROJECT_NAME` 隔离容器、网络、aBridge 命名卷和镜像名；不设置时两套环境争用同名容器和卷，重建镜像互相覆盖。`YUXI_STATE_DIR` 隔离 PostgreSQL、Redis、MinIO、Milvus 与 etcd、Neo4j、用户工作区、Skill 目录和沙盒命名空间；两个槽位指向同一目录会写同一份数据并共用沙盒上限。宿主端口被占用时启动失败。`SANDBOX_CONTAINER_IMAGE` 不设置时两个槽位共用 `yuxi-sandbox:<版本>`，另一槽位重建会替换它，本槽位下次启动的 Runner 就用新镜像。`YUXI_CORS_ORIGINS` 默认只允许 `localhost:5173` 和 `127.0.0.1:5173`，第二套前端的请求会被浏览器拒绝。

沙盒容器的名字和并发计数按 Runner 数据挂载的宿主路径区分：Compose 里这个路径是 `${YUXI_STATE_DIR}/yuxi/threads`，Runner 检查自身容器的挂载得到宿主绝对路径，取哈希写成标签 `yuxi.scope`，容器名形如 `yuxi-sandbox-<scope>-…`。数据目录不同的槽位各自计数，`SANDBOX_CONTAINER_MAX_CONTAINERS` 默认 32；两个槽位指向同一个目录时共用命名空间和这个上限。Runner 跑在宿主机上时用 `SANDBOX_CONTAINER_HOST_DATA_DIR` 显式给出宿主路径。

## 配置第二个槽位

在已初始化的开发目录里编辑 `.env`；`.env` 里已有的 `YUXI_PUBLIC_URL` 和 `ABRIDGE_PUBLIC_ORIGIN` 不会跟着端口变化，照抄示例前先核对这两行。

```dotenv
COMPOSE_PROJECT_NAME=yuxi-dev-a
YUXI_STATE_DIR=../yuxi-dev-a-data
SANDBOX_CONTAINER_IMAGE=yuxi-dev-a-sandbox:dev

YUXI_API_PORT=25050
YUXI_FRONTEND_PORT=25173
YUXI_ABRIDGE_PORT=28765
YUXI_CORS_ORIGINS=http://localhost:25173,http://127.0.0.1:25173
YUXI_POSTGRES_PORT=25432
YUXI_REDIS_PORT=26379
YUXI_MINIO_API_PORT=29000
YUXI_MINIO_CONSOLE_PORT=29001
YUXI_MILVUS_PORT=29530
YUXI_MILVUS_HEALTH_PORT=29091
YUXI_NEO4J_HTTP_PORT=27474
YUXI_NEO4J_BOLT_PORT=27687
# 留空或删除这两行时地址跟随上面的端口；已有显式值要改成新端口
# YUXI_PUBLIC_URL=http://localhost:25173
# ABRIDGE_PUBLIC_ORIGIN=http://localhost:28765
```

每个槽位用独占的数据目录和空闲端口。新槽位首次启动要带 `--build`，因为镜像名随项目名变化。

需要 MinerU 时用 `docker compose --profile all up -d --build` 启动并设置独立的 `YUXI_MINERU_PORT`；MinerU 固定使用 GPU 0 和宿主 IPC，两个槽位同时启用会共用它们。

启动：

```bash
docker compose config --quiet
docker compose up -d --build
```

常用命令：

```bash
docker compose ps
docker compose logs api worker sandbox-runner
docker compose down  # 停止并保留数据
```

## 确认隔离生效

- `docker compose config` 输出的项目名、状态目录、各服务 `ports` 和 `sandbox-image` 的 `image` 都是本槽位的值；`api`、`worker` 和 `abridge` 的 `YUXI_PUBLIC_URL`、`ABRIDGE_PUBLIC_ORIGIN` 指向本槽位的 `YUXI_FRONTEND_PORT` 和 `YUXI_ABRIDGE_PORT`。
- `docker compose ps` 里容器名带项目名前缀。`identity-init`、`storage-init` 和 `app-init` 显示已退出属于正常状态，它们成功退出后 API、worker 和 Runner 才启动。
- `curl --fail http://localhost:<YUXI_API_PORT>/api/system/ready` 返回 `status: ready`。沙盒降级时接口仍返回 ready 并标记 `degraded: true`，所以它不能代替一次真实对话。
- 打开 `http://localhost:<YUXI_FRONTEND_PORT>` 登录并发送一条消息。浏览器没有被跨域拒绝，说明来源配置生效。
- 运行过沙盒命令后，`docker ps -a --filter label=yuxi.managed=true` 里的容器名形如 `yuxi-sandbox-<scope>-…`，两个槽位的 `<scope>` 不同，说明沙盒命名空间已经分开。
- 数据落在本槽位的 `YUXI_STATE_DIR` 下，能看到 `postgresql`、`redis`、`neo4j`、`milvus/milvus`、`milvus/etcd`、`milvus/minio`、`yuxi/threads`、`yuxi/skill-sources` 和 `yuxi/skill-projections` 目录。另一个槽位已停止时，它的目录不再变化。

## 数据规则

一个运行中的槽位只允许一套 API、worker 和 `app-init` 写入。同一槽位可在 `docker compose down` 后交给 Schema 版本相同的分支；`app-init` 只在空库建基线或核对版本号与代码完全一致，版本不同或缺当前基线的表都拒绝启动，API 和 worker 启动时再核对一次。Schema 不兼容时新建槽位并用空数据目录，不修改 `yuxi_schema_migrations` 伪装兼容，换回旧分支也需要另一个空目录。知识库备份须停机后整套进行，见[停机备份与恢复演练](../advanced/deployment.md#停机备份与恢复演练)。不提交 `.env` 或状态目录；不对需要保留的槽位执行 `docker compose down -v`，它会删除 aBridge 数据卷和凭据卷，下次启动重新生成签名密钥和登录凭据，已有设备登记和平台连接需重建。未经明确授权，Agent 不得删除 volume、状态目录、`.env` 或生产数据。

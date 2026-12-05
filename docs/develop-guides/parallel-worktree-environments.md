# 并行开发环境

单套开发环境按[快速开始](../intro/quick-start.md)准备配置，运行 `make up`。默认 Container 沙盒需要 `container` profile。只读代码或不启动服务时无需创建槽位。

## 配置独立槽位

两套服务需要同时运行，或分支之间的 Schema 不兼容时，在各自的开发代码目录配置独立的 Compose 项目、数据目录、宿主端口和沙盒镜像标签。兼容分支可在原服务停止后复用同一槽位。生产环境使用独立配置和数据，禁止复制生产凭据。

在已初始化的开发目录中编辑 `.env`。以下是第二个槽位的示例，示例把数据放在代码目录之外；每个槽位使用独占的数据目录，端口须空闲。Compose 通过项目名区分容器和网络；`SANDBOX_CONTAINER_IMAGE` 决定沙盒构建和 runner 使用的镜像，使用独立标签可避免另一套环境重建时覆盖它。

```dotenv
COMPOSE_PROJECT_NAME=yuxi-dev-a
YUXI_STATE_DIR=../yuxi-dev-a-data
SANDBOX_CONTAINER_IMAGE=yuxi-dev-a-sandbox:dev

YUXI_API_PORT=25050
YUXI_FRONTEND_PORT=25173
YUXI_CORS_ORIGINS=http://localhost:25173,http://127.0.0.1:25173
YUXI_POSTGRES_PORT=25432
YUXI_REDIS_PORT=26379
YUXI_MINIO_API_PORT=29000
YUXI_MINIO_CONSOLE_PORT=29001
YUXI_MILVUS_PORT=29530
YUXI_MILVUS_HEALTH_PORT=29091
YUXI_NEO4J_HTTP_PORT=27474
YUXI_NEO4J_BOLT_PORT=27687
```

需要 MinerU 时，同时启用 `container` 和 `all`，并设置独立的 `YUXI_MINERU_PORT`。

启动：

```bash
docker compose --profile container config --quiet
docker compose --profile container up -d --build
```

常用命令：

```bash
docker compose --profile container ps
docker compose --profile container logs api worker sandbox-runner
docker compose --profile container down  # 停止并保留数据
```

容器名由 Compose 生成，例如 `yuxi-dev-a-api-1`。命令和脚本应使用 service 名，不要依赖具体容器名。

## 数据规则

- 一个运行中的槽位只允许一套 API、worker 和 `app-init` 写入。
- 同一槽位可以在执行 `docker compose --profile container down` 后交给兼容分支使用。
- Schema 不兼容时创建新槽位，不修改 `yuxi_schema_migrations` 伪装兼容。
- 知识库同时依赖 PostgreSQL、MinIO、Milvus 和 Neo4j。复制时必须在停机后备份整套状态。
- 不提交 `.env` 或状态目录，不对需要保留的槽位执行 `docker compose down -v`。
- 未经明确授权，Agent 不得删除 volume、状态目录、`.env` 或生产数据。

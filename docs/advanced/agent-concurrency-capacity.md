# Agent 并发容量

供部署管理员核算 API、worker、数据库连接和执行节点容量；资源规格以目标 Cube 节点实测为准。

## 当前运行模型

- `ARQ_MAX_JOBS` 是单个 worker 的执行上限，AgentRun、后台作业和控制工作共用；后台作业另受 PostgreSQL 全局最多 4 个 `running` claim 限制。
- 协作树 Run 上限由 `max_cooperation_concurrency` 控制，默认 12；保存只接受 1 到 20 的整数，其余值返回 `400`，读取只钳制上界：已存超过 20 的值按 20 生效，已存的 0 或负值会让配置解析报错、领取名额失败。上限在领取下一次执行时读取，调低不取消已领取的 Run；该限额只约束单棵协作树。
- Run 事件写入 Redis Stream，默认保留 7200 秒（`RUN_EVENTS_STREAM_TTL_SECONDS`）；单个 SSE 连接最长 30 分钟（`RUN_SSE_MAX_CONNECTION_MINUTES`），到点服务端结束流，客户端带最后一个 `id` 作为 `Last-Event-ID` 重新订阅。
- 取消先在 PostgreSQL 提交 durable 状态，再写带 TTL 的 Redis key；每个运行中的 Run 约每 200ms 读一次，100 个活跃 Run 的读取上界约 500 次/秒。
- Cube 按用户创建并复用持久 VM，空闲后按 `SANDBOX_IDLE_SECONDS` 休眠；同一用户的 Run 共用这台 VM，协作树成员共用 Project Workdir，节点、模板和挂载要求见[沙盒配置与运维](./sandbox-operations.md)。

PostgreSQL 是 Input、Turn、Run 和终态的事实来源；Redis 中的 Stream、取消 key 和缓存是可恢复的短期状态，不能用 Redis 命中代替终态验证。

## 默认推荐配置

Compose 默认值：`ARQ_MAX_JOBS=140`，Redis 池各 256，PostgreSQL 池各 120 + 40，LangGraph 池 API 10、worker 120，`POSTGRES_MAX_CONNECTIONS=600`。单 API 单 worker 的池预算 450，剩余 150 覆盖初始化、健康检查和运维；每多一份 API 加 170，每多一份 worker 加 280，一 API 两 worker 达 730，超过默认 600，需要先调整池或数据库容量。这些是上限求和，不代表已建立的连接数。

报 `QueuePool limit ... reached` 时用 `./scripts/pg-idle-in-transaction-diagnose.sh -p <compose项目名> [--top 20] [-w 5]` 采集；脚本只支持标准内置 PostgreSQL，外部 `POSTGRES_URL` 或目标无法核验时拒绝采集。采集角色需超级用户或 `pg_read_all_stats`，否则无权读取的会话会被报成零。

## 调整容量

分别确定 worker 作业并发、活跃用户 VM 数、每棵协作树的 Run 数和模型请求速率；收缩 Redis 池前观察 `connected_clients`、连接池错误和 SSE 事件完整性。执行节点按实际 Cube 模板和活跃用户 VM 实测，为宿主、Cube 控制服务和共享文件系统留余量。从低并发逐档加压，记录池等待、节点资源和业务结果，再决定执行槽和池大小。

## 应用和验证

压测会产生真实模型费用，会创建会话并使用用户 VM。先在独立测试环境准备凭据、目标 Agent 和 Cube 节点，确认没有生产任务。改环境文件后要重建读取该变量的容器，数据库重建连接前需要停机窗口。就绪地址用 Web 入口（默认 80 端口）。生产压测把 `--base-url` 改为 Web 入口。

```bash
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --force-recreate postgres api
docker compose --env-file .env.prod -f docker-compose.prod.yml up -d --force-recreate --scale worker=1 worker
curl --fail http://localhost/api/system/ready
```

```bash
python -m backend.test.performance load \
  --base-url http://localhost:5050 \
  --scenario sandbox \
  --concurrency 1,10,20,50,100 \
  --task-seconds 20 \
  --collect-local-resources
```

通过条件：Input/Turn/Run 因果标识一致，SSE 工具生命周期完整，PostgreSQL 终态正确，readiness 恢复，Run 租约和命令句柄清理完成。`--collect-local-resources` 只采样当前 Compose 和本机资源，远端 Cube 节点需单独采样；Cube 用户 VM 按空闲策略保留并休眠。退出码或 HTTP 200 只是辅助信号，协议、凭据和输出边界见[性能与容量测试](../develop-guides/testing-guidelines.md#性能评测)。

# 前端测试缓存耗尽共享宿主磁盘

日期：2026-10-21
Owner：frontend/test/helpers/createTestServer.js
关联决策：[SSR 测试缓存生命周期](../decisions/implemented/2026-10-21-architecture-convergence.md#测试宿主)

## 影响

前端测试的 Vite 临时缓存耗尽共享宿主磁盘，并发完整 unit 重跑放大了累积占用。生产 worker 因 Redis AOF 写入空间不足报 `MISCONF` 并自动重启，隔离 PostgreSQL 连接中断，最后两项协作 E2E 和完整后端 unit 失败。恢复后生产健康检查通过，生产数据与业务完整性未由本轮测试核验。

## 事实时间线

时间均为 Asia/Shanghai（UTC+08:00），来源是本轮缓存目录元数据、运行进程检查、Docker 日志、Redis 持久化状态和隔离 PostgreSQL 恢复记录。

- 17:56 起本轮测试创建多个独占 `yuxi-vite-test-*` 缓存目录。
- 18:05:17.142–18:05:38.214（已保存日志窗口）：生产 worker 因 Redis AOF 写入空间不足报 `MISCONF` 并自动重启，测试进程报 `ENOSPC`，宿主可用容量降至约 2.1 MB。
- 18:06:40 隔离 PostgreSQL 恢复可用；18:10:47 只读检查生产 ready 为 HTTP 200，Redis AOF 写入、AOF 重写与 RDB 保存状态均为 ok。
- 恢复：停止本轮全量前端测试并确认无活跃测试进程，只清理 17:56–18:05 创建、sourcemap 来源属于本仓库的 113 个缓存目录，回收约 5.5 GB；保留业务 volume、state 与环境配置，未手动修改生产配置或删除生产持久化数据。

## 因果链

测试缓存持续占用磁盘，宿主容量耗尽，Redis AOF 与测试写入失败，生产 worker 自动重启。测试与生产使用不同的 Compose 数据资源，却共享同一宿主文件系统，环境隔离没有隔离磁盘容量。

默认客户端 discovery 会创建依赖 optimizer，而测试宿主只读 SSR 模块，唯一监听 HTTP 的测试只读 PDF CMap 静态文件。关闭期间删除报 `ENOTEMPTY` 并残留 `deps_temp`，与预构建仍在写入一致；负控只证明旧配置会启动 client optimizer，close 与目录重建的交错未确定性复现。

## 安全网为何漏过

既有断言只覆盖业务和 SSR 结果，没有断言 optimizer 未启动、关闭后缓存目录已删除且不再生成。独占 cacheDir 只隔离命名，不限制总容量，并发完整测试放大了累积写入。删除失败被当作暂态竞争并增加重试，没有先关闭不需要的预构建。

## 修正与验证

修复 Owner 和直接 oracle 见[关联决策](../decisions/implemented/2026-10-21-architecture-convergence.md#测试宿主)。修复只修改测试 helper 的客户端 discovery 配置，保留 shipping Vite 配置与真实 SSR/静态资源链路。不增加生产部署配置或自动清理业务数据。

Reproducer 用旧测试宿主启动真实 Vite，加载生产模块，关闭后回读独占缓存和客户端 optimizer。`cd frontend && node --test --test-concurrency=1 test/unit/testServerLifecycle.test.js test/unit/sessionCooperation.test.js test/unit/pdfPreviewAssets.test.js` 通过 11 项；生命周期用例确认 client depsOptimizer 不存在，close 后立即与 300 ms 后 cacheDir 均为 ENOENT。

独立 Reviewer 复核生命周期与 PDF 用例 2 项通过。修复后 `cd frontend && pnpm run test:unit` 756 passed，0 failed/skipped/cancelled，本轮缓存目录残留 0、剩余容量约 5.4 GB；受影响 host 后端全 unit 串行重跑 3080 passed，隔离生命周期/协作 E2E 串行重跑 30 passed、0 skip。远程 CI 未运行，磁盘耗尽时的环境失败不计为通过。

## 防复发措施

`createTestServer` 用途限定为 SSR 与静态资源测试；生命周期 unit 并入既有前端完整测试入口，失败必须让 gate 非零退出。持续门禁是 optimizer 与缓存生命周期 unit，清理只作用于测试自己拥有的目录。本轮完整测试串行执行，未引入跨 Agent 全局锁。

## 未解决风险

宿主磁盘共享仍然存在，没有为本轮引入配额、独立文件系统或部署监控机制。其他构建工具、缓存与业务数据增长仍能耗尽同一容量。生产 Redis 在拒绝写入期间的调用失败、重试与业务完整性未全面核验。健康检查只能证明当前可用，不能补证事故期间的业务结果。

## 后续有限核验

2026-10-21 19:01:39（UTC+08:00）通过生产 API 容器已有连接执行聚合查询，事务为 `REPEATABLE READ READ ONLY`，单语句超时 5 秒、锁等待超时 1 秒；未读取业务正文，未修改生产数据或重启服务。

18:00–18:15 内按 `created_at` 新建的 Input、Run、BackgroundJob 记录均为 0，Input 消费归属、Message 执行归属和 Turn 结果指针检查未见不一致，但部分集合为空。此前创建的执行、客户端未持久化的请求和 Redis 拒绝期间的外部调用不在覆盖范围内。

`running` / `cancel_requested` Run 中租约为空或已过期的数量、`running` BackgroundJob 数量、终态完成超过 15 分钟仍待清理的 Run 数量均为 0，未发现需要修复的滞留记录；缺少事故前基线，不能证明历史请求无丢失或外部副作用无影响。

## 现象与证据入口

证据边界：日志只覆盖已保存窗口，窗口外的写入失败无记录；清理范围外的数据未动；optimizer 机制属判断，未确定性复现。健康恢复、空集合和缺少事故前基线都不能证明生产业务完整性。

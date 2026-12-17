# Run 终态沙盒清理移出数据库事务

## 简介

一次 Run 结束时销毁沙盒要几十秒，这段等待原先发生在持有 Run 行锁的数据库事务里：用户取消和 retry 领取排在后面，整条会话会跟着串行停摆。团队把销毁挪到事务和行锁之外，清理责任用持久标志加短事务确认，并按领取代次区分新旧清理者。代价是并发的清理者可能各发一次幂等销毁请求；迟到的销毁只作用于它自己那一代，不会误删新一代的资源。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/agents/services/run_lifecycle.py

## 问题

`complete_run_runtime_cleanup` 在持有 `AgentRun` 行 FOR NO KEY UPDATE 锁的事务内调用 `get_sandbox_provider().cleanup_run`，这是阻塞式 runner HTTP：

- 生产现场实测单次数十秒；`idle in transaction` 的归因都在 worker 侧，末条 SQL 停在会话查询。
- 期间 worker 连接空闲在事务中，Run 行锁被钉住，取消释放与 retry 领取一并排队。
- `settle_waiting_cancel` 更在持有 Thread/Turn 锁的事务内嵌套这个调用，一次慢清理就放大成整条会话串行停摆。

## 决策

沙盒销毁不持数据库事务与行锁，清理责任以持久标志与短事务确认闭合。

### 实现方案

- `complete_run_runtime_cleanup` 在 Run 行锁内读清理标志及最新 Attempt 的 `(attempt_no, worker_id)`。领取使用同一行锁，并在同一事务写入新 Attempt。
- 锁外按该 owner 销毁资源，随后重新取得 Run 行锁。责任已解除时返回 True；仍待清理时，仅在两次读取的 Attempt 相同（含均为空）时清除标志，否则返回 False，留给新一代清理者。
- retry 释放后用户取消仍属于原 Attempt，首次销毁成功即可结束 Turn。
- `settle_waiting_cancel` 先在无行锁的短事务中校验 Thread、Turn 和 Run 的用户与应用作用域，再销毁等待点所属的 Run 环境。持有 Thread/Turn 锁后，复查同一 Run 仍绑定到待取消的等待点且清理责任已解除，再清除 checkpoint 并结束 Turn。
- 调用方（runner 终态收尾、`reconcile_pending_runtime_cleanups`、取消落点）不变。`runtime_cleanup_pending` 仍是"外部清理未完成"的唯一事实，中途崩溃由 lease 过期与恢复扫描兜底重试。

## 替代方案

- 用 Run 的状态、owner 与更新时间判定代次：retry 释放会清空 Run owner，取消还会改状态和时间戳，同一次销毁成功后仍会留下清理责任。Attempt 序号只在重新领取时增长，持久 owner 同时标识 provider 资源。
- 保留事务、给 `cleanup_run` 加超时：慢响应仍在锁内，超时后清理未完成但事务只能带着未清责任结束，问题从停摆变成漏清理。
- session 级 advisory 锁串行化清理者：需要新增锁工具与连接失效（解锁失败即弃用物理连接）处理，且只互斥清理者、不闭合领取交错；短事务标志加代次 CAS 已满足互斥需求，不引入第二套锁机制。
- 把清理挪到独立后台任务队列：新增状态与调度面；现有恢复扫描已覆盖"进程中途失联"的兜底重试。

## 后果

- 同一 Run 的并发清理者可能各自发起一次销毁 HTTP（幂等、404 容忍），换取不再出现数十秒级 idle in transaction 与行锁占用。
- 迟到销毁误删新一代资源已被 owner 过滤闭合：销毁请求绑定第一段短事务读到的 `AgentRunAttempt.worker_id`，Container/Cube 只作用于该 owner 的资源；新一代容器的 label/命令 owner 不同，DELETE 到达时返回 owner 不匹配或 404，新命令继续运行。领取前就失败的终态 Run 没有 Attempt，按既有语义清理该 Run；终态禁止再次领取。
- `save_messages_from_langgraph_state` 的 yielded→deliver 调用点不消费返回值：责任确认迟失败时由恢复扫描按 `runtime_cleanup_pending` 标志再收敛，交付下一 Run 不依赖旧环境销毁结果。
- `settle_waiting_cancel` 对预读 Run 的判断做一次无害重复读；权威判定仍在锁事务内。
- 无 Schema 变更、无配置项。

## 验证

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| cleanup_run 阻塞期间不持 Run 行锁或数据库事务，责任确认持久生效 | 慢销毁钉住行锁，取消释放和 retry 领取排队，连接池被占 | run_lifecycle.complete_run_runtime_cleanup | `test_runtime_cleanup_does_not_hold_db_transaction_during_release`：真实 PostgreSQL 下以 NOWAIT 取行锁，通过 `pg_stat_activity` 验证清理连接没有事务，销毁前后分别回读清理标志 | 恢复持锁事务内销毁时 NOWAIT 失败。仅保留读事务时 `pg_stat_activity` 断言失败 | Passed |
| 取消落点仍等待清理确认后结束 Turn；旧清理者不得越代清除新一代责任标志 | 取消在清理前放行，或迟到确认吞掉新 attempt 的清理责任 | run_lifecycle 与 leases/runner 既有契约 | `pytest test/integration/services/test_agent_run_lease.py test/integration/services/test_agent_stop_recovery.py` 全量回归；`test_runtime_cleanup_does_not_release_another_generations_flag`（三方交错：标志交还→新领取→再挂起，旧确认醒来只清本代，返回 False） | 去掉代次 CAS（恢复只比布尔）后交错用例红 | Passed |
| retry 清理中取消可在一次销毁后结束 Turn | 同一 Attempt 的状态变化导致成功销毁仍需再试 | run_lifecycle 与 turns.cancel_turn | `test_cancel_during_retry_cleanup_finishes_turn_after_one_release`：真实 PostgreSQL 并发取消，确认销毁前持有责任、销毁后命令消失且 Turn 已取消 | 原 PR 用 Run 状态和时间戳确认时返回 False | Passed |
| 迟到的销毁只作用于其负责的 Attempt，新命令存活且清理责任仍待处理 | 旧清理请求晚于新命令启动，销毁新执行的资源 | run_lifecycle.complete_run_runtime_cleanup 与 provider owner 过滤 | `test_interleaved_cleanup_destroys_only_the_attempt_it_owns`：真实 PostgreSQL 上让一个清理者完成后重新领取并释放 retry，再放行另一个清理者。以文件回读新命令存活，并确认返回 False、新 Attempt 仍待清理 | 省略 owner 后，旧清理者使用全量销毁，新命令文件消失 | Passed |
| 等待取消在销毁前检查 Thread 与 Run 作用域 | 删除的 Thread 或作用域不一致的 Run 被提前销毁 | run_lifecycle.settle_waiting_cancel | `test_waiting_cancel_checks_scope_before_destroying_resources` 回读命令文件、责任标志和 Turn，已有等待取消 E2E 回读队列和 checkpoint 行为 | 移除锁外作用域校验后，非法目标的命令文件消失 | Passed |

交叉链接：与[状态读事务边界](2026-11-17-state-view-releases-read-transaction.md)同族——长阻塞外呼不持有请求/事务级数据库资源。

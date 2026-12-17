# 模型重试耗尽保留失败语义

## 简介

模型调用反复失败、重试用尽之后，Agent 过去仍会返回一条合成出来的错误回答：这条消息不带模型调用审计记录，失败终态关联不到当前 Run，父智能体也读不到子任务的真实失败原因。现在次数重试和网络预算照常执行，耗尽后抛出原始异常，由 Run 和 worker 记录失败；父智能体通过子 Run 结果读到真实失败原因，合成回答不再写入 checkpoint。限流调度、并发配额和历史 checkpoint 迁移不在本次范围内。

状态：implemented
类型：bug-fix
Owner：backend/yuxi/modules/agents/runtime/middlewares/network_retry.py

## 问题

触发条件是模型调用连续失败，直到重试次数用尽。重试中间件默认把耗尽异常合成为一条普通 AIMessage 返回，由此带来两个问题：

- 这条消息没有 model lifecycle 审计记录，失败终态持久化时无法关联到当前 Run。
- 如果再跳过一致性检查，没有输出的失败 Run 会被记成 completed。

验收还要求通过真实 worker 链路证明：子任务失败时，父任务能读到失败并完成清理。

## 决策

本决定部分取代[网络重试预算](./2026-09-10-network-retry-budget-ownership.md)中的次数重试耗尽策略；该记录拥有的网络预算、退避计时与异常分类规则继续有效。

- 统一中间件改用上游的 `on_failure="error"`：次数重试和网络预算保持不变，耗尽后抛出原异常，不再合成消息。
- 失败终态、错误记录和清理由 Run 用例与 worker 负责；`agents/messages.py` 保留输出关联检查。
- 已经产生的部分输出由失败通道保存，带 `is_error` 和当前错误元数据。

范围不含限流调度、并发配额和历史 checkpoint 迁移。

## 替代方案

- 为合成消息打标记并豁免审计：仍需另建失败到 Run 的映射，直接完成会丢失错误语义。
- 关闭重试：失去瞬时故障恢复能力。
- 在重试边界抛出异常：复用已有失败通道，改动最小。

## 后果

- 父智能体通过子 Run 结果读到真实的模型失败原因，并据此决定后续操作。
- 默认继续策略下的合成错误回答不再进入 checkpoint。
- 不需要新增消息标记、持久化豁免或 Run 状态。
- 真实 provider 漂移仍需外部探针校准。
- 网络异常的既有分类、预算与取消行为保持原有实现。

## 验证

| 验收主张 | 失败面 | 语义 Owner | 直接证据 / 命令 | 负向案例 | 当前结果 |
|---|---|---|---|---|---|
| 重试耗尽抛出原异常，恢复后正常返回 | 合成错误回答或关闭重试 | network_retry.py | 同步/异步 unit；相关集合 70 passed | 修改前四个耗尽断言均因 DID NOT RAISE 失败 | Passed |
| 429 Run 失败且父任务可处理、清理、继续请求 | 空成功或级联失败 | run_worker.py / Run repository | deterministic E2E 四种场景、HTTP / SSE / PG 回读 | 恢复 continue 后父任务读取的错误为持久化失败，原始 429 断言失败 | Passed |

最小回归命令：`docker compose exec -T api uv run --no-sync --no-dev pytest test/unit/agents/test_network_retry.py test/unit/services/test_chat_service_sync.py -q`；真实链路：`docker compose exec -T api uv run --no-sync --no-dev pytest test/e2e/test_agent_lifecycle_e2e.py test/e2e/test_agent_lifecycle_subagent_boundaries_e2e.py -k 'model_rate_limit_failure or child_model_retry_exhaustion' -q`。两个 E2E 文件均由 `system-tests.yml` 的独立步骤运行。

真实豆包限流、五子任务并发与历史 execution tree 清理崩溃未复现；验证覆盖正常装配的首次/工具调用后失败、普通/子 Run 和相同线程重复请求。

# Backend 约定

先读[根约定](../AGENTS.md)。Python 版本和 Ruff 配置见 [pyproject.toml](pyproject.toml)。

## 业务边界

- HTTP 路由处理协议、认证和响应。业务流程放在对应模块的 `services`，持久化查询放在 `repositories`。Web 功能使用业务路由。只有用户明确要求对外开放时，才新增或扩展 Public API。
- 跨仓储写入由一个服务管理事务。事务提交后才能投递任务或发布事件。Run 的状态、租约和输出由服务与仓储统一维护。
- HTTP、模型和工具输入、持久化数据、进程通信和用户路径在入口校验。一次性凭据支持幂等重试，撤销后保留撤销记录，重试不得恢复凭据。
- 核心依赖失败时，服务不可接收流量。`/api/system/health` 只表示进程存活，`/api/system/ready` 报告就绪状态。可选能力降级要说明受影响的组件、原因和剩余能力。
- 数据迁移须支持存量数据和重复执行。不可逆操作要说明影响。重构须保持接口、异常和并发行为。

## 验证

从仓库根目录执行，Ruff 使用后端开发依赖。

```bash
(cd backend && uv run ruff check yuxi)
(cd backend && uv run ruff format yuxi --check)
(cd backend && uv run ruff check --select I yuxi)
```

事务、锁、租约和迁移用真实 PostgreSQL 验证，接口用真实 HTTP 验证。涉及 worker、Run 或文件副作用时，核对端到端结果。命令与环境要求见[测试规范](../docs/develop-guides/testing-guidelines.md#常用命令)。

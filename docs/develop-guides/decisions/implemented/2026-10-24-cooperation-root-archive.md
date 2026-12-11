# 会话归档统一未结束工作的判定

状态：implemented
类型：simplification
Owner：backend/yuxi/modules/agents/services/threads.py

## 问题

根会话承担协作树导航入口，归档必须等待整树工作结束。成员归档只需等待自身工作结束，项目删除需要覆盖全部会话。树、成员和项目各自维护工作状态查询，新增清理责任时容易漏掉入口。

## 决策

### 实现方案

[Thread service](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/services/threads.py)决定检查范围和锁序。根归档先锁 Project，再按 Thread ID 锁同用户、APP 的树成员。成员归档只锁自身。检查通过后归档指定 Thread，保留执行历史。

项目删除同样先锁 Project。[Session repository](https://github.com/xerrors/Yuxi/blob/main/backend/yuxi/modules/agents/repositories/sessions.py)按 Thread ID 锁定该项目在各 APP 下的成员，检查这些会话及使用其运行环境的 Run。两个入口共用对待处理 Input、活跃 Turn、未终态 Run、Run 清理和命令清理责任的判断。项目通过检查后，Agent 归档空闲会话，Workspace 在同一事务提交项目软删除。

## 替代方案

- 各归档入口自行判定未结束工作，会把 Agent 和沙盒状态分散到 Workspace。
- 仅保留单 Thread 检查：根会话会隐藏仍有工作的后代。
- 归档时取消整树：将展示操作变成执行控制，违反显式停止语义。

## 后果

根归档保留后代入口，空闲成员则可以在其他成员仍有工作时独立归档。Project → 有序 Session 锁序与创建成员、项目删除保持一致，输入受理不能越过归档判定。

归档检查覆盖事务当下已受理的工作，不冻结后代。根归档后仍为 active 的成员可以接收新的用户工作，根不会自动恢复为 active；这类树通过归档入口重新访问。若产品要求任何后代工作都持续出现在活动导航，需要另行确定根恢复或整树归档的行为，不能由未结束工作查询暗中改变。

## 验证

真实 PostgreSQL 归档测试覆盖根与成员的运行、人工等待、排队和清理场景，独立回读被拒绝的目标仍为 active。结束工作后归档成功。成员场景同时回读根仍 active、Run pending、Turn running。项目删除覆盖 APP 待处理输入、个人会话活跃 Turn 和 Run 结束后的沙盒命令清理。附件回归验证项目归档后仍能恢复已取消 Input 的文件准备。

实际命令（数据库是临时 PostgreSQL 的独立测试库）：

```bash
PYTHONPATH=backend python -m pytest backend/test/integration/services/test_project_thread_archive.py -q -p no:cacheprovider
docker compose exec -T api uv run --no-sync --group test pytest test/unit/services/test_session_thread_status.py -q -p no:cacheprovider
```

PostgreSQL 十一项与 Thread 状态 unit 十一项通过。公开 HTTP 和完整 worker 回归由相关链路测试补充，不以此局部结果替代。

旧能力不存在：Agent 归档入口使用统一的授权会话范围查询，Workspace 仓储只保存 Project 查询和结果。

重新引入条件：出现具有不同持久业务语义的归档对象，且无法用明确的检查范围表达。

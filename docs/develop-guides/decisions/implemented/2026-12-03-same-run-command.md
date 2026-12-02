# 同一 Run 内等待沙盒长命令

状态：implemented
类型：feature
Owner：backend/yuxi/modules/agents/runtime/sandbox/run_commands.py

## 问题

模型等待沙盒命令的硬超时窗口内无法做独立工作。提前恢复模型控制权后，尚未收取命令结果的模型也可能向用户发布错误结论。

## 决策

### 实现方案

模型通过 `execute` 启动命令，约 10 秒后可通过同一 Run 中的新 `wait_command` 调用领取终态。工具审计在启动前提交首次执行许可，Worker attempt 持有执行句柄和待领取状态。读取复核当前租约和用户、APP、Workdir 归属。重放原声明不会启动新进程。新 attempt 遇到已登记的命令时停止整段自动重试，保留已有工具结果。失去原执行时返回 `unknown`。

Container runner 采集 Docker 执行流和超时事实，Cube provider 采集 envd 进程事件并继续依赖持久命令句柄清理。两种执行器继续使用各自的硬超时和 Run 生命周期。同步调用保留原有结果契约。

模型调用开始时标记存在待领结果，公开适配器在创建正文 item 前执行发布限制。模型试图直接结束时，运行图要求它生成新的 `wait_command` 调用，模型通过正常工具路径收取结果后再作答。

## 替代方案

- 始终同步等待。长命令期间模型无法继续其他独立工作。
- 由后台作业接管。需要另外定义执行归属、工作目录回收和跨 Run 触发语义。

## 后果

工具保留最近 16 KiB 输出。需要审批、用户回答或协作等待的调用延后到领取结果之后。待领期间继续发布工具调用和结果，正文延后到模型领取终态之后。已知无法强制指定工具的模型继续走同步入口。兼容 provider 无法给出有效强制调用时，Run 显式失败并由生命周期清理。

## 验证

- 使用现有 Container Agent E2E 入口重放提前作答。实时 SSE、断线续订和公开 Items 只出现正确的失败结论。PostgreSQL 工具审计记录独立调用 ID、同一命令 ID 和真实退出码。Viewer 回读一次写入。
- 同一入口核对快命令、硬超时与手动退出 124、取消后无下一次写入、其他 Run 读句柄和伪造 runner 归属。真实 Docker 隔离用例核对取消回执和进度。
- 工具投影 integration 使用真实 PostgreSQL 检查接续 Run 的重放许可。Container E2E 核对 worker 重试领取新 attempt 后拒绝重跑原命令，并通过 Viewer 回读单次写入。

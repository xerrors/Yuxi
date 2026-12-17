# 模型重试耗尽合成回答破坏终态关联

日期：2026-09-23
Owner：backend/yuxi/modules/agents/runtime/middlewares/network_retry.py
关联决策：[模型重试耗尽保留失败语义](../decisions/implemented/2026-09-23-model-retry-failure.md)

## 影响

[Issue #1062](https://github.com/xerrors/Yuxi/issues/1062)：子智能体 429 重试耗尽后输出一致性异常，连带主运行清理失败；普通与子智能体共用同一重试中间件，均受影响。

## 事实时间线

2026-09-23，隔离 Compose 回放确认旧 continue 行为使父智能体读到“最终输出持久化或绑定失败”；切换 error 策略后保留 429 原因，父任务与清理完成。

## 因果链

provider 持续限流使次数重试耗尽，上游中间件默认 continue 把异常合成为普通 AIMessage。它没有 model lifecycle 审计记录，chat_service 无法关联到当前 Run 的最终消息，输出持久化错误覆盖真实失败。

## 安全网为何漏过

次数重试单测只验证上游默认行为，未检查与 Yuxi Run / audit 契约的兼容性；网络预算测试只覆盖显式抛出路径。

## 修正与验证

统一中间件显式配置 `on_failure="error"`。单测验证同步与异步、零次与两次重试均保留原异常；E2E 经真实 API、worker、HTTP / SSE 与 PostgreSQL 覆盖普通与子 Run、父任务读取失败和重复请求。恢复旧策略后 unit 四项失败、子任务 E2E 在“父任务收到真实 429 原因”处失败，命令与结果见[决策记录](../decisions/implemented/2026-09-23-model-retry-failure.md#验证)。

## 防复发措施

耗尽错误的 oracle 由真实异常、Run 失败字段、部分输出错误元数据和父任务工具结果组成；单测与 Runtime System Tests 的确定性 E2E gate 拒绝合成回答、原因丢失、失败后无法继续运行三类回归。

## 未解决风险

真实 provider 的限流节奏、五子任务并发和历史清理崩溃仍需现场或外部探针验证；本修复不声称解决所有 runtime cleanup 故障。

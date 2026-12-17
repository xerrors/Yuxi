# 机制详解

面向开发者与运维人员，说明运行状态、事实归属、权限和失败恢复；部署与参数查[部署参考](../advanced/deployment.md)、[配置参考](../advanced/configuration.md)。

## 按问题找页面

资源看不到、共享授权或撤权异常，看[资源权限](./resource-permissions.md)；排队、重复提交、取消或卡住，看[输入队列与调度](./agent-request-queue.md)；一次运行的配置、模型、Skill 和用量，看[Agent 运行时上下文](./agent-runtime.md)；长对话变慢、工具结果被压缩，看[上下文压缩](./context-compression.md)；文件读不到、路径对不上、后台命令没回收，看[沙盒与文件系统](./sandbox.md)；MCP 断开、工具不可用或调用身份不对，看[MCP 授权与运行身份](./mcp.md)；解析、入库、检索失败或 Agent 读不到知识库，看[知识库](./knowledge-base.md)。

## 从一个任务开始

先沿用户动作走一遍“身份 → 决策 → 持久事实 → 失败恢复 → 验证”，再读对应机制页。

容易混淆的名称和边界：Session 映射 sessions 表，id 是内部行主键，thread_id 是业务身份；agent_id 保存 Agent.slug，见[Public API](../advanced/agents-public-api.md)；Input 是原始输入，Receipt 是幂等接收事实；租约属于 Run，Turn 只从指定结果 Run 取最终输出；Workdir 由 workspace 边界校验归属，路径不能互换；Agent Run、schedule occurrence 和 BackgroundJob 各自登记和写回失败，不能合并生命周期。

排查一条消息，先在输入队列找接收、消费和投递，再读运行上下文的执行与结算；HTTP 返回不等于外部清理完成。设计取舍见[决策记录](../develop-guides/decisions/README.md)。

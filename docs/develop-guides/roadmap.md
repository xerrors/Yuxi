# 开发路线图

这里只记录尚未完成的方向，不代表已实现，也不保证发布；需求和优先级随 Issue、讨论和维护资源调整。已发布的功能和修复见[版本变更记录](./changelog.md)。

## 计划中的不兼容方向

- 进一步解除 API、worker 对共享文件系统的依赖，支持更清晰的分布式部署边界；API、worker 与执行节点现在通过共享目录读写用户数据和 Skill 投影，见[沙盒配置与运维](../advanced/sandbox-operations.md)。涉及部署和数据的变化，等方案确定后再说明兼容范围；Milvus 3 部署、后台作业的提交与执行边界、资源权限收敛已落地，不在这份路线图里。

## 知识库

- 增加按关键词排序的 `query_keywords` 工具，并丰富检索结果的 metadata 和标签；现有知识工具见[工具系统](../agents/tools-system.md)。

## 其他

- 继续完善基于 DeepAgents 文件后端的 Memory 方案，明确与现有用户级 Memory 的边界；现有用户级 Memory 的开关、文件位置和大小上限见[Agent 运行时上下文](../mechanisms/agent-runtime.md)。

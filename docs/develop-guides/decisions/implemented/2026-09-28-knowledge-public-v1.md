# Knowledge 查询与工具的 Public v1 边界

## 简介

外部知识库查询原先只有未版本化路径，命令行工具还在用旧路径，也没有只能查知识库的凭据。决定在 Public v1 开放五个查询和六个同名只读工具，知识库 Key 只能访问这些路径。双入口和旧路径兼容窗口后来被移除重复接口的决定取代，现在只保留工具接口。

状态：implemented
类型：architecture
Owner：backend/yuxi/api/routers/public_v1/knowledge.py

## 问题

- **对外查询没有版本号。** external 查询只在未版本化的 `/api/knowledge/databases/external*` 提供，CLI 也依赖这条旧路径。
- **凭据粒度太粗。** API Key 只有 full 和 agents，只想查知识库的调用方拿不到受限凭据。
- **查询语义无法复用。** Agent 的七个知识库工具封装在 toolkit 中，外部 API 拿不到它们的可见性判断和查询语义。

## 决策

本记录的 external 双入口与兼容窗口决定由[移除重复的 Knowledge external API](2026-10-09-remove-knowledge-external-api.md)取代。当前仅提供 Public 工具接口；其余用户身份、资源可见性与沙盒下载边界继续适用。下文保留原决定的背景与代价。

### 开放范围

Public v1 注册现有五个 external 查询操作，路径为 `/api/v1/knowledge/databases/external*`；另注册六个与 Agent 工具同名的只读操作，路径为 `/api/v1/knowledge/tools/{name}`。

### 凭据与权限

普通用户 JWT、full Key 和 knowledge Key 均可访问这些 Public 查询。`knowledge` Key 只可进入 external 查询子树和明确列出的六个工具路径；`auth_middleware.py` 拥有 API 面限制。service 以绑定用户查询可见知识库，Agent 会话还受其启用范围约束。Knowledge 不处理 `End-User-Id`。

### 模块分工

查询逻辑归 `yuxi.services.knowledge.tools`。Agent toolkit 保留 LangGraph 上下文与输出适配，Public 路由只组装 HTTP 输入与响应。

### 下载边界

Agent 与外部 MCP 仅提供五个查询工具，不提供原件下载；范围由[工具边界收敛决策](./2026-10-23-knowledge-mcp-simplification.md)拥有。

### 兼容、迁移与持久化

CLI external 调用使用新路径；前端 API 层提供相同的五个 external 调用，管理与上传调用仍使用原路径。旧 external 路径暂保留并标记弃用。前端管理路由没有迁入 Public v1。`models_business.py`、`manager.py` 与 `storage_migration.py` 拥有持久化约束，从当前 main 的 business Schema v9 一次升级到 v10。

## 替代方案

- 同时迁移管理与上传：扩大本次契约与权限面，还需处理现有前端响应和写入语义，故不采用。
- 立即删除旧 external 路径：仓库外调用方尚无迁移完成证据，故保留弃用窗口。
- 允许 `knowledge` Key 进入整个 `/api/v1/knowledge/*`：会使未来新增的管理路由意外获权，故限制到 external 子树与六条只读工具路径。
- 对外转发 `download_kb_file` 到任意沙盒：独立查询请求没有受信任的会话沙盒 Owner，故不采用。

## 后果

迁移期有两组 external 路径，旧路径不接受 `knowledge` Key。前端新增的 external 客户端目前没有产品页面消费者；现有管理页面继续使用原接口。CLI 的受限 Key 导入在 `/auth/me` 返回 403 时，改用 external 列库验证该 Key。工具接口使用与 Agent 同名的输入字段和结果；HTTP 返回 400/404，而 Agent 工具把错误转为可读字符串。

## 验证

真实 HTTP integration 覆盖 JWT 与受限 Key 的工具调用、下载和其他 API 面拒绝、管理路由未迁入、跨用户知识库不可见。Agent toolkit 单测核对共享 service 的结果。隔离 PostgreSQL migration 测试覆盖 v9→v10 约束升级和重复执行。CLI 与前端单测核对 external 请求路径、方法与参数；前端 lint、build 和浏览器组件渲染核对新增权限选项。

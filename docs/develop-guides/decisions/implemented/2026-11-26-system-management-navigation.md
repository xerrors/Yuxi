# 系统管理导航与旧链接迁移

## 简介

管理员要从侧栏管理模型供应商、API 接入、用户和部门，所有登录用户都要管理自己可见的 API Key，已发布的书签还带着标签和锚点。系统管理页按角色开放标签，旧的 `/agent-manage`、`/dashboard` 和反馈链接迁到新路由，其余参数和锚点保留；Key 管理放到「设置 → API Key」，普通用户从头像菜单进入设置。前端升级不需要数据库迁移。

状态：implemented
类型：feature
Owner：frontend/src/pages/SystemManageView.vue

## 问题

管理员需要从侧栏管理模型供应商、API 接入、用户和部门，所有登录用户都需要管理自己可见的 API Key。已发布的书签会携带标签和锚点。

## 决策

系统管理的侧栏入口和路由对管理员开放，包含「模型供应商」和「用户管理」。超级管理员还能访问「API 集成」「系统概览」和「智能体反馈」。所有登录用户都从「设置 → API Key」管理后端授权范围内的 Key。部门目录并入用户管理，见[用户管理与部门目录合并](./2026-12-05-user-management-department-sidebar.md)。智能体配置与定时任务的入口拆分见[智能体管理内嵌编辑](./2026-11-29-agent-management-detail-pane.md)。

### 实现方案

`frontend/src/app/router/index.js` 将 `/agent-manage` 的模型供应商和 API 集成书签迁移到 `/system-manage`，保留其他查询参数和锚点，并执行管理员路由守卫。系统管理页按角色提供标签，旧 `tab=departments` 书签落到用户管理。设置弹窗按需加载 API Key 面板，知识库 MCP 弹窗复用应用布局的设置入口。Key 的可见性及 APP 概览授权由后端身份服务和仓储执行。统计和接入说明见[API 集成入口与知识库 MCP 接入说明](./2026-10-28-api-integration-surface.md)。

旧 `/dashboard` 书签迁移到系统概览，旧反馈链接迁移到智能体反馈，并保留其他参数和锚点。两个面板共用系统管理页头。

## 替代方案

- 将智能体配置一起迁入系统管理会改变常用入口，原智能体页也无法同时承载配置和定时任务。
- 在同一标签内嵌用户与部门切换会增加一层导航，独立标签让两项管理从页头直接打开；该取舍已被[用户管理与部门目录合并](./2026-12-05-user-management-department-sidebar.md)取代，部门目录改为用户管理的左侧面板。
- 将系统概览和智能体反馈放在「数据总览」下会形成两层标签，两个独立标签可从页头直接打开。
- 将 Key 管理与 APP 概览放在同一标签会要求普通用户进入系统管理才能操作自己的凭据。

## 后果

普通用户通过头像菜单进入设置。超级管理员进入 API 集成或手动刷新时读取最新的接入数据。设备和运行环境的入口见[个人空间设备与运行环境决定](./2026-11-29-workspace-devices-environment.md)。现有数据继续由各业务 API 管理，前端升级无需执行数据库迁移。

## 验证

在运行页面用 Playwright 执行 `frontend/test/browser/systemManagement.js`。检查旧书签、新入口、普通用户直达系统管理时被拒绝、部门管理员直达集成链接时不加载概览、普通用户在设置中创建和回读 Key、知识库 MCP 打开设置后保留详情页且关闭设置后键盘焦点回到触发按钮，以及超级管理员读取 APP 概览。浏览器覆盖 1440 和 1024 CSS 像素宽度，管理 API 使用合成响应。

`frontend/test/browser/apiIntegrationSurfaces.js` 核对统计错误恢复和实际服务的 OpenAPI 端点。`frontend/test/browser/sessionSidebar.js` 验证离开系统管理后回到原对话时仍保留草稿。

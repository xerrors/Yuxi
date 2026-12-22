/**
 * API模块索引文件
 * 导出所有API模块，方便统一引入
 */

// 导出API模块
export * from './system_api' // 系统管理API
export * from './knowledge_api' // 知识库管理API
export * from './agent_api' // 智能体API
export * from './background_jobs' // 任务管理API
export * from './department_api' // 部门管理API
export * from './mcp_api' // MCP API
export * from './skill_api' // Skills API
export * from './tool_api' // 工具 API
export * from './mention_api' // 提及搜索 API
export * from './user_api' // 用户资源 API
export * from './user_config_api' // 用户配置 API
export * from './auth_api' // 认证与用户管理 API
export * from './project_api' // Project API
export * from './scheduled_agent_api' // 用户 Agent 定时任务 API
export * from './workspace_api' // Workspace API

// 导出基础工具函数
export {
  apiGet,
  apiPost,
  apiPut,
  apiDelete,
  apiAdminGet,
  apiAdminPost,
  apiAdminPut,
  apiAdminDelete,
  apiSuperAdminGet,
  apiSuperAdminPost,
  apiSuperAdminPut,
  apiSuperAdminDelete
} from './base'

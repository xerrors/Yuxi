import { apiPost, apiPut, apiDelete, apiGet, apiAdminGet, apiAdminPost, apiAdminPut, apiAdminDelete } from './base'

/**
 * MCP 服务器管理 API 模块
 * 包含 MCP 服务器的增删改查和工具管理功能
 */

const BASE_URL = '/api/system/mcp-servers'

// =============================================================================
// === MCP 服务器 CRUD ===
// =============================================================================

/**
 * 获取 MCP 服务器配置，可限定为允许直接选择的连接器。
 * @returns {Promise} - 服务器列表
 */
export const getMcpServers = async ({ directOnly = false, signal } = {}) => {
  return apiGet(directOnly ? `${BASE_URL}?direct_only=true` : BASE_URL, { signal })
}

/**
 * 获取单个 MCP 服务器配置
 * @param {string} name - 服务器名称
 * @returns {Promise} - 服务器配置
 */
export const getMcpServer = async (name) => {
  return apiAdminGet(`${BASE_URL}/${encodeURIComponent(name)}`)
}

/**
 * 创建新的 MCP 服务器
 * @param {Object} data - 服务器配置数据
 * @returns {Promise} - 创建结果
 */
export const createMcpServer = async (data) => {
  return apiAdminPost(BASE_URL, data)
}

/**
 * 更新 MCP 服务器配置
 * @param {string} name - 服务器名称
 * @param {Object} data - 更新数据
 * @returns {Promise} - 更新结果
 */
export const updateMcpServer = async (name, data) => {
  return apiAdminPut(`${BASE_URL}/${encodeURIComponent(name)}`, data)
}

/**
 * 删除 MCP 服务器
 * @param {string} name - 服务器名称
 * @returns {Promise} - 删除结果
 */
export const deleteMcpServer = async (name) => {
  return apiAdminDelete(`${BASE_URL}/${encodeURIComponent(name)}`)
}

// =============================================================================
// === MCP 服务器操作 ===
// =============================================================================

/**
 * 测试 MCP 服务器连接
 * @param {string} name - 服务器名称
 * @returns {Promise} - 测试结果
 */
export const testMcpServer = async (name) => {
  return apiAdminPost(`${BASE_URL}/${encodeURIComponent(name)}/test`, {})
}

/**
 * 更新 MCP 服务器启用状态
 * @param {string} name - 服务器名称
 * @param {boolean} enabled - 是否启用
 * @returns {Promise} - 切换结果
 */
export const updateMcpServerStatus = async (name, enabled) => {
  return apiAdminPut(`${BASE_URL}/${encodeURIComponent(name)}/status`, { enabled })
}

// =============================================================================
// === MCP 工具管理 ===
// =============================================================================

/**
 * 获取 MCP 服务器的工具列表
 * @param {string} name - 服务器名称
 * @returns {Promise} - 工具列表
 */
export const getMcpServerTools = async (name) => {
  return apiAdminGet(`${BASE_URL}/${encodeURIComponent(name)}/tools`)
}

/**
 * 切换单个工具的启用状态
 * @param {string} serverName - 服务器名称
 * @param {string} toolName - 工具名称
 * @returns {Promise} - 切换结果
 */
export const toggleMcpServerTool = async (serverName, toolName) => {
  return apiAdminPut(
    `${BASE_URL}/${encodeURIComponent(serverName)}/tools/${encodeURIComponent(toolName)}/toggle`,
    {}
  )
}

export const mcpApi = {
  saveCredentials: (slug, secret, configRevision) => apiPut(`${BASE_URL}/${encodeURIComponent(slug)}/connection`, { secret, config_revision: configRevision }),
  testConnection: (slug) => apiPost(`${BASE_URL}/${encodeURIComponent(slug)}/test`, {}),
  connect: (slug) => apiPost(`${BASE_URL}/${encodeURIComponent(slug)}/connection`, {}),
  disconnect: (slug) => apiDelete(`${BASE_URL}/${encodeURIComponent(slug)}/connection`),
  complete: (result) => apiPost(`${BASE_URL}/oauth/complete`, { result }),
  getMcpServers,
  getMcpServer,
  createMcpServer,
  updateMcpServer,
  deleteMcpServer,
  testMcpServer,
  updateMcpServerStatus,
  getMcpServerTools,
  toggleMcpServerTool
}

export default mcpApi

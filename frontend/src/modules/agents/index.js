// 模块公开模型与用例入口；UI 组件见 ./ui/**/*.vue。
export { useAgentStore } from './model/agent'
export {
  getAgentConfigOptionDescription,
  getAgentConfigOptionLabel,
  getAgentConfigOptionValue,
  getAgentConfigOptions,
  getVisibleAgentResourceSelection,
  normalizeAgentConfigurableItems,
  resolveAgentContextConfig
} from './model/agentConfigUtils'
export { AgentValidator } from './model/agentValidator'
export { cloneShareConfig, createGlobalReadShareConfig, getShareConfigLabel } from './model/shareConfig'

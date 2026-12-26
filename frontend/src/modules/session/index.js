// 模块公开模型与用例入口；UI 组件见 ./ui/**/*.vue。
export { formatWorkReference, openWorkReference } from './model/workReference'
export { useChatThreadsStore } from './model/chatThreads'
export { useSessionRuntimeStore } from './model/sessionRuntime'
export { useChatUIStore } from './model/chatUI'
export { useSessionFeedbackStore } from './model/sessionFeedback'
export { entryDraftHandoff } from './model/thread_draft'
export { getToolIcon } from './model/toolIcons'
export { DEFAULT_TOOL_APPROVAL_MODE } from './model/toolApproval'

/** 会话读取与输入的明确模式，避免用已加载的数据反推会话类型。 */
export const SESSION_KINDS = Object.freeze({
  AGENT: 'agent',
  ASSISTANT: 'assistant'
})

/** 会话时间线只依赖这些展示能力，不判断具体后端类型。 */
export const DEFAULT_TIMELINE_POLICY = Object.freeze({
  isConversation: false,
  isInboxMessage: () => false,
  isCreatedSessionMessage: () => false,
  deliveryLabel: () => ''
})

/** 会话输入所需的最小能力，发送器不判断具体会话类型。 */
export const DEFAULT_INPUT_POLICY = Object.freeze({
  confirmReceipt: false,
  startRun: true,
  showOptimisticWhileRunning: false,
  clearStreamingAfterAccepted: true,
  resetOnRejected: true,
  retainOptimisticUntilConversation: false,
  isDelivered: () => false
})

/** 对话型会话读取与消息投影所需的最小能力。普通 Agent 不使用该能力。 */
export const DEFAULT_CONVERSATION_POLICY = Object.freeze({
  toMessages: (items) => items || [],
  compareItems: () => 0,
  groups: (messages) => messages.map(message => ({
    displayKey: message.displayKey || message.id,
    messages: [message],
    status: 'finished'
  })),
  isVisibleInput: () => true
})

/** 公开流只依赖这些事件能力，不判断具体业务会话类型。 */
export const DEFAULT_EVENT_POLICY = Object.freeze({
  refreshConversationAfterTool: () => false
})

export function normalizeSessionKind(sessionKind, legacyAssistant = false) {
  if (sessionKind === SESSION_KINDS.ASSISTANT || legacyAssistant) return SESSION_KINDS.ASSISTANT
  return SESSION_KINDS.AGENT
}

export function createSessionAdapters({
  agentApi,
  assistantApi,
  assistantConversationApi = assistantApi,
  assistantItemsApi = agentApi,
  assistantTimeline = DEFAULT_TIMELINE_POLICY,
  assistantConversationPolicy = DEFAULT_CONVERSATION_POLICY,
  assistantEventPolicy = DEFAULT_EVENT_POLICY
}) {
  return Object.freeze({
    [SESSION_KINDS.AGENT]: Object.freeze({
      kind: SESSION_KINDS.AGENT,
      api: agentApi,
      items: agentApi,
      input: DEFAULT_INPUT_POLICY,
      timeline: DEFAULT_TIMELINE_POLICY,
      conversationPolicy: null,
      eventPolicy: DEFAULT_EVENT_POLICY
    }),
    [SESSION_KINDS.ASSISTANT]: Object.freeze({
      kind: SESSION_KINDS.ASSISTANT,
      api: assistantApi,
      items: assistantItemsApi,
      timeline: Object.freeze({ ...DEFAULT_TIMELINE_POLICY, ...assistantTimeline, isConversation: true }),
      conversation: (...args) => assistantConversationApi.getAssistantConversation(...args),
      conversationPolicy: Object.freeze({ ...DEFAULT_CONVERSATION_POLICY, ...assistantConversationPolicy }),
      eventPolicy: Object.freeze({ ...DEFAULT_EVENT_POLICY, ...assistantEventPolicy }),
      input: Object.freeze({
        ...DEFAULT_INPUT_POLICY,
        confirmReceipt: true,
        startRun: false,
        showOptimisticWhileRunning: true,
        clearStreamingAfterAccepted: false,
        resetOnRejected: false,
        retainOptimisticUntilConversation: true,
        isDelivered: ({ runtime, threadId, inputId }) =>
          runtime.conversationMessages?.[threadId]?.some(item => item.type === 'human' && item.input_id === inputId) || false
      })
    })
  })
}

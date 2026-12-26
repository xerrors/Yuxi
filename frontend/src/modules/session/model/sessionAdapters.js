import { agentApi, assistantSessionApi } from '@/apis'
import {
  assistantDeliveryLabel,
  compareConversationItems,
  conversationGroups,
  conversationItemsToMessages,
  isAssistantWebInput
} from './assistantMessages'
import { createSessionAdapters } from './sessionAdapter'

/** 创建应用内会话适配器，业务类型只在这个组合边界装配。 */
export function createDefaultSessionAdapters() {
  return createSessionAdapters({
    agentApi,
    assistantApi: assistantSessionApi,
    assistantConversationApi: agentApi,
    assistantTimeline: {
      isInboxMessage: (message) => message?.type === 'assistant-mail',
      isCreatedSessionMessage: (message) => message?.type === 'created-session',
      deliveryLabel: assistantDeliveryLabel
    },
    assistantConversationPolicy: {
      toMessages: conversationItemsToMessages,
      compareItems: compareConversationItems,
      groups: conversationGroups,
      isVisibleInput: isAssistantWebInput
    },
    assistantEventPolicy: {
      refreshConversationAfterTool: ({ item, call }) =>
        item?.type === 'function_call_output' &&
        item.status === 'completed' &&
        ['send', 'send_to_user', 'create_session'].includes(call?.name)
    }
  })
}

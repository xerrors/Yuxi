import { MessageProcessor } from './messageProcessor.js'
import { normalizeToolCalls } from './toolCallProjection.js'
import { collapseRunProcess } from './runProcessGrouping.js'

/** 将相邻推理和工具调用按顺序归组，正文保持独立。 */
export const getMessageGroupDisplayItems = (
  group,
  { collapseIntermediate = false, runTiming = null } = {}
) => {
  if (!Array.isArray(group?.messages) || group.messages.length === 0) return []

  const items = []

  group.messages.forEach((message, index) => {
    if (message.type !== 'ai') {
      items.push({
        type: 'message',
        key: message.id || `message-${index}`,
        message,
        sourceIndex: index
      })
      return
    }

    const { content, reasoningContent } = MessageProcessor.parseAssistantMessageBody(message)
    // 相邻的推理和工具共用首条记录的分组标识，正文会打断分组。
    const appendEntry = (entry) => {
      const previous = items.at(-1)
      if (previous?.type === 'tool-group') {
        previous.entries.push(entry)
        return
      }
      const segment = entry.type === 'tool' ? 'tools' : 'reasoning'
      items.push({ type: 'tool-group', key: `tool-group-${message.id || index}-${segment}`, entries: [entry] })
    }

    if (reasoningContent) {
      appendEntry({
        type: 'reasoning',
        key: `reasoning-${message.id || index}`,
        content: reasoningContent
      })
    }

    if (content || message.error_type || message.extra_metadata?.error_type) {
      items.push({
        type: 'message',
        key: message.id || `message-${index}`,
        message: reasoningContent ? { ...message, reasoning_content: '' } : message,
        sourceIndex: index
      })
    }

    normalizeToolCalls(message.tool_calls).forEach((toolCall, toolIndex) => {
      appendEntry({ type: 'tool', key: `tool-${message.id || index}-${toolCall.id || toolIndex}`, toolCall })
    })
  })

  return collapseRunProcess(items, collapseIntermediate, runTiming)
}

import { computed } from 'vue'
import { storeToRefs } from 'pinia'
import { useSessionRuntimeStore } from './sessionRuntime'
import { MessageProcessor } from './messageProcessor'
import { getMessageRunId } from './messageDebug'
import { groupRunContinuations } from './runProcessGrouping'

/** 从共享消息事实派生阅读和导出分组，不拥有第二份消息状态或连接。 */
export function useThreadMessageProjection(threadId, isConversation = () => false) {
  const runtime = useSessionRuntimeStore()
  const { threadMessages, threadRuns, conversationMessages, conversationRuns } = storeToRefs(runtime)
  const { getThreadState, sessionAdapterFor } = runtime
  const currentThreadState = computed(() => getThreadState(threadId.value))
  const currentAdapter = computed(() => sessionAdapterFor(threadId.value, isConversation()))
  const conversationPolicy = computed(() => currentAdapter.value.conversationPolicy)
  const currentThreadMessages = computed(() =>
    (isConversation() ? conversationMessages : threadMessages).value[threadId.value] || []
  )
  const currentThreadRuns = computed(() =>
    (isConversation() ? conversationRuns : threadRuns).value[threadId.value] || []
  )
  const runGroups = computed(() => {
    const state = currentThreadState.value
    const messages = currentThreadMessages.value.map((item) => ({
      ...item,
      content: state?.displayText[item.id] ?? item.content
    }))
    const inputIds = new Set(
      messages.filter((item) => item.type === 'human').map((item) => item.input_id)
    )
    // 助理主对话与只读轨迹共享运行状态。轨迹只展示来自服务端的执行记录。
    const trace = currentAdapter.value.timeline.isConversation && !isConversation()
    const pending = trace ? [] : Object.values(state?.optimisticInputs || {}).flat()
    if (isConversation()) {
      const isVisibleInput = conversationPolicy.value.isVisibleInput
      for (const input of state?.queuedInputs || []) {
        if (!isVisibleInput(input)) continue
        pending.push(input.message || {
          id: input.input_id, type: 'human', content: input.content || '',
          created_at: input.created_at, delivery_status: input.status,
          extra_metadata: { input_id: input.input_id }
        })
      }
    }
    const optimistic = pending.filter((item) => {
      const inputId = item.extra_metadata?.input_id
      if (inputIds.has(inputId)) return false
      if (inputId) inputIds.add(inputId)
      return true
    })
    if (isConversation()) {
      return conversationPolicy.value.groups([...messages, ...optimistic], currentThreadRuns.value)
    }
    const groups = MessageProcessor.convertServerHistoryToMessages(
      [...messages, ...optimistic],
      currentThreadRuns.value
    )
    for (const group of groups) {
      if (
        state?.isStreaming &&
        (group.run?.id === state.activeRunId ||
          group.messages.some(
            (item) =>
              getMessageRunId(item) === state.activeRunId || item.id === state.pendingInputId
          ))
      ) {
        group.status = 'streaming'
      }
    }
    return groupRunContinuations(groups)
  })

  return { runGroups, currentThreadRuns }
}

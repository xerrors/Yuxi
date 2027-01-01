import { createItemState } from './agentItems.js'

const IDLE_QUEUE_SNAPSHOT = Object.freeze({
  status: 'ready',
  queue_paused: false
})

/** 同一会话的所有排队输入共用一个轮询和取消信号。 */
export function stopInputQueueMonitor(threadState) {
  const monitor = threadState?.inputQueueMonitor
  if (!monitor) return
  clearTimeout(monitor.timer)
  monitor.controller?.abort()
  threadState.inputQueueMonitor = null
}

export function useAgentThreadState({ chatState, flushThread }) {
  const getThreadState = (threadId) => {
    if (!threadId) return null
    if (!chatState.threadStates[threadId]) {
      chatState.threadStates[threadId] = {
        displayText: {},
        isStreaming: false,
        cancellationPending: false,
        cooperationWaiting: false,
        settledCooperationTurns: new Map(),
        approvalSubmitting: false,
        approvalModeSaving: false,
        runStateVersion: 0,
        runStreamAbortController: null,
        runReconnectTimer: null,
        runReconnectAttempts: 0,
        activeRunId: null,
        activeReasoning: null,
        hiddenReasoningParts: new Set(),
        currentTurnId: null,
        turnStatus: null,
        detail: null,
        detailVersion: 0,
        viewedVersion: 0,
        activeRunSteerable: false,
        threadCursor: null,
        pendingInputId: null,
        pendingInterrupt: null,
        agentStateRequestVersion: 0,
        itemState: createItemState(),
        optimisticInputs: {},
        historyLoaded: false,
        readingReady: false,
        readingLoading: false,
        readingError: null,
        agentState: null,
        contextCompressing: false,
        queuedInputs: [],
        queueSnapshot: { ...IDLE_QUEUE_SNAPSHOT },
        continueQueueInFlight: false,
        inputQueueMonitor: null
      }
    }
    return chatState.threadStates[threadId]
  }

  const stopRunObservation = (threadId, threadState) => {
    flushThread?.(threadId)
    threadState.runStreamAbortController?.abort()
    clearTimeout(threadState.runReconnectTimer)
  }

  const cleanupThreadState = (threadId) => {
    if (!threadId) return
    const threadState = chatState.threadStates[threadId]
    if (!threadState) return

    stopRunObservation(threadId, threadState)
    stopInputQueueMonitor(threadState)
    delete chatState.threadStates[threadId]
  }

  const resetThreadExecution = (threadId, { preserveInputMonitors = false } = {}) => {
    const threadState = getThreadState(threadId)
    if (!threadState) return

    stopRunObservation(threadId, threadState)
    threadState.runStreamAbortController = null
    threadState.runReconnectTimer = null
    if (!preserveInputMonitors) stopInputQueueMonitor(threadState)

    threadState.optimisticInputs = {}
    threadState.pendingInputId = null
    threadState.activeReasoning = null
    threadState.hiddenReasoningParts.clear()
  }

  return {
    getThreadState,
    cleanupThreadState,
    resetThreadExecution
  }
}

export { IDLE_QUEUE_SNAPSHOT }

import { reactive, ref, computed, watch, onScopeDispose } from 'vue'
import { defineStore } from 'pinia'
import { agentApi } from '@/apis'
import { useUserStore } from '@/modules/identity'
import { handleChatError } from '@/shared/lib/errorHandler'
import { useChatThreadsStore } from './chatThreads'
import { useAgentThreadState } from './useAgentThreadState'
import { isCooperationCancellationEvent, useAgentRunStream } from './useAgentRunStream'
import { useAgentInputQueue } from './useAgentInputQueue'
import { useAgentStreamHandler } from './useAgentStreamHandler'
import { useStreamSmoother } from './useStreamSmoother'
import { getStreamingReasoning, itemsToMessages, mergeItemSnapshot } from './agentItems'
import { pendingInterruptFromWaitpoint } from './toolApproval'
import { useSessionFeedbackStore } from './sessionFeedback'
import { isCooperationWaitRun } from './runProcessGrouping'
import { createDefaultSessionAdapters } from './sessionAdapters'
import { normalizeSessionKind, SESSION_KINDS } from './sessionAdapter'

/** 协作摘要与首读使用相同的轮次、执行段和等待状态进行核对。 */
const executionSnapshot = (turnId, status, currentRunId, resultRunId, runStatus, waitingFor) =>
  JSON.stringify([turnId, status, currentRunId, resultRunId, runStatus, waitingFor])

/** 两次会话详情必须指向同一状态、执行段和正式结果。 */
const sameExecution = (a, b) =>
  a?.id === b?.id && a?.status === b?.status &&
  a?.current_run_id === b?.current_run_id && a?.result_run_id === b?.result_run_id

const isSettled = (status) => ['completed', 'failed', 'cancelled'].includes(status)

/** 按服务端身份更新同一条记录，读取旧页与补齐新页共用这一条合并路径。 */
function mergeById(current, incoming) {
  const byId = new Map(current.map((item) => [item.id, item]))
  for (const item of incoming) {
    const displayKey = byId.get(item.id)?.displayKey
    byId.set(item.id, displayKey ? { ...item, displayKey } : item)
  }
  return [...byId.values()]
}

/** 只在最新一页内回退 20 个来源。来源未必产生气泡，不能从更早的可见页反推增量起点。 */
function conversationTail(page, order, fallback) {
  const cursors = [...new Set(page.data.map(item => item.cursor))]
  return cursors.at(order === 'desc' ? 20 : -21) ?? fallback
}

/** 先追上最新进度，再从已读区间下界查找提交时间晚于排序时间的旧记录。 */
async function refreshConversationWindow(paging, messages, readPage, { fresh, poll }) {
  const pending = [...new Set(messages.filter(item => item.refresh).map(item => item.cursor))]
  const offset = paging.refreshOffset < pending.length ? paging.refreshOffset : 0
  let refreshIds = pending.slice(offset, offset + 100)
  const tail = paging.tail
  let after = tail
  while (true) {
    const page = await readPage(after, 'asc', refreshIds)
    if (!page) return
    if (refreshIds.length) paging.refreshOffset = offset + refreshIds.length
    paging.tail = conversationTail(page, 'asc', after)
    if (!page.has_more || !page.last_id || page.last_id === after) break
    after = page.last_id
    refreshIds = []
  }

  // 每五次轮询额外回查一页，重连则一直读到本轮增量起点。翻页位置只由用户加载旧页时更新。
  const oldest = paging.hasMore ? paging.after : undefined
  if (poll) paging.polls++
  const shouldRecheck = fresh || (poll && paging.polls % 5 === 0)
  if (tail === oldest || !shouldRecheck) return
  if (fresh || !paging.recheck) paging.recheck = { after: oldest, until: tail }
  do {
    const { after, until } = paging.recheck
    const page = await readPage(after, 'asc')
    if (!page) return
    // 整页没有可见气泡时，仍由来源游标推进。
    const done = !page.has_more || !page.last_id || page.last_id === after ||
      page.last_id === until || page.data.some(item => item.cursor === until)
    paging.recheck = done ? null : { after: page.last_id, until }
  } while (fresh && paging.recheck)
}

/** 每个 Thread 共享运行数据和订阅，视图仅注册展示回调。 */
export const useSessionRuntimeStore = defineStore('sessionRuntime', () => {
  const user = useUserStore()
  const chatThreads = useChatThreadsStore()
  const feedback = useSessionFeedbackStore()
  const sessionAdapters = createDefaultSessionAdapters()
  const chatState = reactive({ threadStates: {} })
  const threadMessages = computed(() =>
    Object.fromEntries(
      Object.entries(chatState.threadStates)
        .filter(([, state]) => state.historyLoaded || Object.keys(state.itemState.items).length)
        .map(([id, state]) => [id, itemsToMessages(
          Object.values(state.itemState.items), getStreamingReasoning(state)
        )])
    )
  )
  const threadRuns = ref({})
  const historyPages = reactive({})
  const conversationPages = reactive({})
  const conversationSnapshots = reactive({})
  const conversationMessages = computed(() =>
    Object.fromEntries(Object.entries(conversationSnapshots).map(([id, snapshot]) => [id, snapshot.messages]))
  )
  const conversationRuns = computed(() =>
    Object.fromEntries(Object.entries(conversationSnapshots).map(([id, snapshot]) => [id, snapshot.runs]))
  )
  const pendingSends = reactive({})
  const observers = new Map()
  const requests = new Map()
  const historyReads = new Map()
  const cooperationSnapshots = new Map()
  let detailVersion = 0
  const streamSmoother = useStreamSmoother({
    getThreadState: (id) => chatState.threadStates[id] || null
  })
  const { getThreadState, cleanupThreadState, resetThreadExecution } = useAgentThreadState({
    chatState,
    onBeforeResetThread: streamSmoother.resetThread,
    onBeforeCleanupThread: streamSmoother.resetThread
  })

  /** 同一类在途读取共用 Promise，释放视图后旧结果不能写回新状态。 */
  const once = (key, action) => {
    if (requests.has(key)) return requests.get(key)
    const request = Promise.resolve()
      .then(action)
      .finally(() => {
        if (requests.get(key) === request) requests.delete(key)
      })
    requests.set(key, request)
    return request
  }
  const notify = (name, payload) => {
    for (const observer of observers.get(payload.threadId) || []) observer[name]?.(payload)
  }
  const isCurrentThreadState = (threadId, state) => chatState.threadStates[threadId] === state
  const peekThreadState = (threadId) => chatState.threadStates[threadId] || null
  const sessionAdapterFor = (threadId, legacyConversation = false) => {
    const state = peekThreadState(threadId)
    const kind = normalizeSessionKind(state?.sessionKind, legacyConversation)
    return sessionAdapters[kind]
  }
  const sessionApiFor = (threadId) => sessionAdapterFor(threadId).api
  const inputPolicyFor = (threadId) => sessionAdapterFor(threadId).input
  const isConversationState = (state) => Boolean(sessionAdapters[state?.sessionKind]?.conversation)
  const timelinePolicyFor = (threadId, legacyAssistant = false) => {
    const state = peekThreadState(threadId)
    const kind = normalizeSessionKind(state?.sessionKind, legacyAssistant)
    return sessionAdapters[kind].timeline
  }

  /** 较早发起的详情读取不能覆盖更新的读取或修改回执。 */
  const publishThreadDetail = (threadId, detail, state, version) => {
    if (!state || !isCurrentThreadState(threadId, state) || detail?.id !== threadId || version < state.detailVersion)
      return false
    state.detail = detail
    state.detailVersion = version
    return true
  }

  /** 创建回执建立详情，配置和归档回执只更新会话元数据。 */
  const applyThreadDetail = (threadId, detail, state = peekThreadState(threadId)) => {
    if (detail?.id !== threadId) return false
    if (!state?.detail) return publishThreadDetail(threadId, detail, state, ++detailVersion)
    const { title, is_pinned, archived, tool_approval_mode } = detail.yuxi
    return publishThreadDetail(threadId, {
      ...state.detail,
      agent: detail.agent,
      yuxi: { ...state.detail.yuxi, title, is_pinned, archived, tool_approval_mode }
    }, state, ++detailVersion)
  }

  /** 已查看回执只更新未读标记，旧详情读取仍能发布其他字段。 */
  const applyThreadViewed = (threadId, detail, state) => {
    if (!state?.detail || !isCurrentThreadState(threadId, state) || detail?.id !== threadId) return
    const { unread } = detail.yuxi
    state.viewedVersion = ++detailVersion
    state.detail = { ...state.detail, yuxi: { ...state.detail.yuxi, unread } }
    chatThreads.updateThreadSummary(threadId, { yuxi: { unread } })
  }

  /** 详情与侧栏共享授权结果；侧栏只刷新已加载条目的摘要。 */
  const readThreadDetail = async (threadId, state) => {
    const version = ++detailVersion
    const runVersion = state.runStateVersion
    const detail = await sessionApiFor(threadId).getPublicThread(threadId)
    const unread = state.viewedVersion > version ? state.detail.yuxi.unread : detail.yuxi.unread
    if (publishThreadDetail(threadId, { ...detail, yuxi: { ...detail.yuxi, unread } }, state, version)) {
      const { title, is_pinned, archived } = detail.yuxi
      chatThreads.updateThreadSummary(threadId, {
        ...(state.runStateVersion === runVersion ? { status: detail.status } : {}),
        yuxi: { title, unread, is_pinned, archived }
      })
    }
    return detail
  }

  /** 不同读取范围各自执行，按请求顺序向同一 item 投影发布结果。 */
  const scheduleHistoryRead = (threadId, read, sharedKind) => {
    if (!observers.has(threadId)) return Promise.resolve()
    const state = peekThreadState(threadId)
    const key = sharedKind && `${sharedKind}:${threadId}`
    if (requests.has(key)) return requests.get(key)
    const previous = historyReads.get(threadId)
    const execute = async () => {
      await previous?.catch(() => {})
      if (!isCurrentThreadState(threadId, state)) return
      try {
        return await read(state)
      } catch (error) {
        if (isCurrentThreadState(threadId, state)) handleChatError(error, 'load')
        throw error
      }
    }
    const pending = (key ? once(key, execute) : execute()).finally(() => {
      if (historyReads.get(threadId) === pending) historyReads.delete(threadId)
    })
    historyReads.set(threadId, pending)
    return pending
  }

  const readPage = (threadId, after, turnId) =>
    sessionAdapterFor(threadId).items.getSessionItems(threadId, { after, turnId, limit: 100 })

  /** 持久内容与所属 Run 一起合并；正式结果来自明确的 Turn 快照。 */
  const createHistoryMerge = (threadId, state) => {
    const runs = new Map((threadRuns.value[threadId] || []).map((run) => [run.id, run]))
    return {
      items(items, pageRuns) {
        mergeItemSnapshot(state.itemState, items)
        for (const run of pageRuns || []) runs.set(run.id, run)
      },
      finish(fresh = false) {
        const mergedRuns = [...runs.values()]
        threadRuns.value[threadId] = mergedRuns
        streamSmoother.flushThread(threadId)
        readHistoricalCooperationTurns(threadId, state, mergedRuns)
        void feedback.load(threadId, (threadMessages.value[threadId] || [])
          .filter((message) => message.phase === 'final_answer' && message.execution_status === 'completed')
          .map((message) => message.run_id), fresh)
      }
    }
  }

  /** 保留单轮接口已确认的协作终态，供当前和历史消息读取。 */
  const rememberSettledCooperationTurn = (state, turn) => {
    if (state.settledCooperationTurns.has(turn.id)) return
    if (!isSettled(turn.status) || !turn.yuxi.runs?.some(isCooperationWaitRun)) return
    state.settledCooperationTurns.set(turn.id, {
      id: turn.id, status: turn.status, current_run_id: turn.yuxi.current_run_id
    })
  }

  /** 旧协作等待段保留原 Run 状态，按明确 Turn 回读历史终态。 */
  const readHistoricalCooperationTurns = (threadId, state, runs) => {
    const currentTurnId = state.detail?.yuxi.current_turn?.id
    if (!currentTurnId) return

    let resumedRunIds
    for (const run of runs) {
      const turnId = run.turn_id
      if (!isCooperationWaitRun(run) || !turnId || turnId === currentTurnId || state.settledCooperationTurns.has(turnId)) continue

      // 已有续跑快照时，原等待段已不再是该轮当前 Run。
      resumedRunIds ??= new Set(runs.map((run) => run.resume_from_run_id))
      if (resumedRunIds.has(run.id)) continue

      void once(`cooperation-history:${turnId}:${threadId}`, async () => {
        const turn = await sessionApiFor(threadId).getThreadTurn(threadId, turnId)
        if (!isCurrentThreadState(threadId, state) || turn.id !== turnId) return
        rememberSettledCooperationTurn(state, turn)
      }).catch(() => {
        // API 层记录读取失败，后续历史读取可重试，当前消息仍可阅读。
      })
    }
  }

  /** Turn 游标只属于指定轮，依序读取这一轮的剩余项目。 */
  const readTurnHistory = async (threadId, state, merge, turnId, after) => {
    let page
    do {
      page = await readPage(threadId, after, turnId)
      if (!isCurrentThreadState(threadId, state)) return
      merge.items(page.data, page.yuxi.runs)
      after = page.last_id
    } while (page.has_more)
  }

  /** 读取会话窗口，补齐断开期间的缺口，或沿会话游标向前翻页。 */
  const readThreadWindow = async (threadId, state, merge, { settled, append = false } = {}) => {
    const paging = (historyPages[threadId] ||= { after: null, hasMore: false, loading: false, newest: null })
    let after = append ? paging.after : undefined
    const previousHead = append ? null : paging.newest
    let reachedWindow = !previousHead
    let windowHead
    let oldestTurnItem
    let page
    let pagesRead = 0
    do {
      page = await readPage(threadId, after)
      if (!isCurrentThreadState(threadId, state)) return
      merge.items(page.data, page.yuxi.runs)
      windowHead ??= page.data[0]?.id
      reachedWindow ||= page.data.some((item) => item.id === previousHead)
      if (settled) oldestTurnItem = page.data.findLast((item) => item.turn_id === settled.id)?.id ?? oldestTurnItem
      after = page.last_id
      pagesRead++
    } while (page.has_more && (!reachedWindow || pagesRead < 3))
    return { page, windowHead, oldestTurnItem }
  }

  /** 仅在会话范围内提交分页位置，指定 Turn 内容可在同一投影独立补齐。 */
  const finishThreadWindow = (threadId, state, { page, windowHead }, append = false) => {
    const paging = historyPages[threadId]
    if (append || !paging.after || !page.has_more) {
      paging.after = page.last_id
      paging.hasMore = page.has_more
    }
    if (!append) paging.newest = windowHead ?? null
    state.historyLoaded = true
  }

  /** 首读确认当前 Thread 和窗口，再决定是否补齐已结束的当前轮。 */
  const readLatestWindow = (threadId, opening = false) => scheduleHistoryRead(threadId, async (state) => {
    const merge = createHistoryMerge(threadId, state)
    const version = state.runStateVersion
    const detail = readThreadDetail(threadId, state)
    const current = opening ? (await detail).yuxi.current_turn : null
    if (!isCurrentThreadState(threadId, state)) return
    const settled = isSettled(current?.status) ? current : null
    const [session, window] = await Promise.all([detail, readThreadWindow(threadId, state, merge, { settled })])
    if (!window || !isCurrentThreadState(threadId, state)) return
    if (settled && window.page.has_more) {
      await readTurnHistory(threadId, state, merge, settled.id, window.oldestTurnItem)
      if (!isCurrentThreadState(threadId, state)) return
    }
    const turnId = session.yuxi.current_turn?.id
    const turn = turnId && await sessionApiFor(threadId).getThreadTurn(threadId, turnId)
    if (!isCurrentThreadState(threadId, state)) return
    if (turn) {
      merge.items(turn.yuxi.output, turn.yuxi.runs)
      rememberSettledCooperationTurn(state, turn)
    }
    finishThreadWindow(threadId, state, window)
    if (!state.isStreaming && state.runStateVersion === version) state.turnStatus = session.yuxi.current_turn?.status || null
    merge.finish(!opening || Boolean(settled))
    if (opening) return { current, settled: settled ? turn : null }
  }, opening ? undefined : 'latest')

  /** 首读和旧页倒序，刷新从已读尾部正序补齐。轮询与事件回读共享同一份对话快照。 */
  const fetchAssistantConversation = async ({ threadId, fresh = false, more = false, poll = false }) => {
    if (!threadId || !observers.has(threadId)) return
    const state = getThreadState(threadId)
    if (!isConversationState(state)) return false
    const adapter = sessionAdapterFor(threadId)
    const conversation = adapter.conversation
    const conversationPolicy = adapter.conversationPolicy
    const key = `conversation:${threadId}`
    // 刷新和翻页可能都在等首读结束。每次等待后重新检查，避免其中一个方向被合并掉。
    while ((fresh || more || poll) && requests.has(key)) {
      await requests.get(key).catch(() => {})
      if (!isCurrentThreadState(threadId, state) || !isConversationState(state)) return false
    }
    return once(key, async () => {
      if (!isCurrentThreadState(threadId, state) || !isConversationState(state)) return false
      conversationPages[threadId] ||= {
        after: null, hasMore: false, loading: false, refreshOffset: 0, polls: 0, recheck: null
      }
      conversationSnapshots[threadId] ||= { messages: [], runs: [] }
      const paging = conversationPages[threadId]
      const snapshot = conversationSnapshots[threadId]
      if (more && !paging.hasMore) return
      const readPage = async (after, order, refreshIds = []) => {
        if (!isConversationState(state)) return
        const page = await conversation(threadId, { after, order, limit: 100, refreshIds })
        if (!isCurrentThreadState(threadId, state) || !isConversationState(state)) return
        const incoming = conversationPolicy.toMessages([...page.data, ...(page.yuxi?.refreshed || [])])
        if (incoming.length) {
          const pending = pendingSends[threadId]
          if (!more && pending?.confirmReceipt && incoming.some(message =>
            message.type === 'human' && message.input_id && !message.inbox_id &&
            !snapshot.messages.some(item => item.id === message.id)
          )) {
            await pending.confirmReceipt()
            if (!isCurrentThreadState(threadId, state) || !isConversationState(state)) return
          }
          // Web 每次只提交一条用户消息。只交接对应气泡的渲染键，不改消息身份或合并同一 Input 的其他记录。
          for (const message of incoming) {
            if (message.type !== 'human' || !message.input_id) continue
            const local = state.optimisticInputs[message.input_id]?.[0]
            if (local) {
              message.displayKey = local.id
              delete state.optimisticInputs[message.input_id]
            }
          }
          snapshot.messages = mergeById(snapshot.messages, incoming).sort(conversationPolicy.compareItems)
        }
        if (page.yuxi?.runs?.length) snapshot.runs = mergeById(snapshot.runs, page.yuxi.runs)
        return page
      }
      paging.loading = !poll
      try {
        if (!more && state.conversationLoaded) {
          await refreshConversationWindow(paging, snapshot.messages, readPage, { fresh, poll })
          return
        }
        const page = await readPage(more ? paging.after : undefined, 'desc')
        if (!page) return
        paging.after = page.last_id
        paging.hasMore = page.has_more
        if (!more) paging.tail = conversationTail(page, 'desc', paging.hasMore ? paging.after : undefined)
        state.conversationLoaded = true
      } catch (error) {
        if (!poll) handleChatError(error, 'load')
        throw error
      } finally {
        if (isCurrentThreadState(threadId, state)) paging.loading = false
      }
    })
  }

  /** 分别更新公开轨迹与已打开的助理主聊天。 */
  const refreshThreadHistory = async (threadId) => {
    const state = peekThreadState(threadId)
    if (!isConversationState(state) || state.historyLoaded) await readLatestWindow(threadId)
    if (isConversationState(state) && state.conversationLoaded) {
      await fetchAssistantConversation({ threadId, fresh: true })
    }
  }

  /** 分页仅使用所读 Thread 的游标，不重新读取会话详情和当前轮。 */
  const loadOlderHistory = (threadId) => scheduleHistoryRead(threadId, async (state) => {
    const paging = historyPages[threadId]
    if (!paging?.hasMore) return
    paging.loading = true
    try {
      const merge = createHistoryMerge(threadId, state)
      const window = await readThreadWindow(threadId, state, merge, { append: true })
      if (!window || !isCurrentThreadState(threadId, state)) return
      finishThreadWindow(threadId, state, window, true)
      merge.finish()
    } finally {
      if (isCurrentThreadState(threadId, state)) paging.loading = false
    }
  }, 'older')

  /** 回读明确的 Turn；保留阅读窗口、当前运行和其他轮次状态。 */
  const reconcileTurnHistory = (threadId, turnId, { fullTrace = false } = {}) => scheduleHistoryRead(threadId, async (state) => {
    const merge = createHistoryMerge(threadId, state)
    // 事件面板只订阅一轮。该轮终态同样须补齐轨迹，其他轮次只刷新主聊天。
    const traceObserved = [...observers.get(threadId)].some(observer => observer.traceTurnId === turnId)
    if (!fullTrace && isConversationState(state) &&
        !traceObserved && state.conversationLoaded && !state.historyLoaded) {
      await fetchAssistantConversation({ threadId, fresh: true })
      if (!isCurrentThreadState(threadId, state)) return
      return sessionApiFor(threadId).getThreadTurn(threadId, turnId)
    }
    await readTurnHistory(threadId, state, merge, turnId)
    if (!isCurrentThreadState(threadId, state)) return
    const turn = await sessionApiFor(threadId).getThreadTurn(threadId, turnId)
    if (!isCurrentThreadState(threadId, state)) return
    merge.items(turn.yuxi.output, turn.yuxi.runs)
    rememberSettledCooperationTurn(state, turn)
    merge.finish(true)
    if (!fullTrace && isConversationState(state) && state.conversationLoaded) {
      await fetchAssistantConversation({ threadId, fresh: true })
    }
    return turn
  })

  const fetchAgentState = (threadId) => {
    const state = peekThreadState(threadId)
    if (!state) return Promise.resolve(false)
    const runVersion = state.runStateVersion
    return once(`state:${runVersion}:${threadId}`, async () => {
      if (!isCurrentThreadState(threadId, state) || state.runStateVersion !== runVersion) return false
      const version = (state.agentStateRequestVersion || 0) + 1
      state.agentStateRequestVersion = version
      try {
        const response = await agentApi.getAgentState(threadId, { includeRelations: false })
        if (
          !isCurrentThreadState(threadId, state) ||
          state.agentStateRequestVersion !== version ||
          state.runStateVersion !== runVersion
        )
          return false
        state.agentState = response.agent_state || null
        return true
      } catch {
        return false
      }
    })
  }

  const { handlePublicEvent } = useAgentStreamHandler({
    getThreadState,
    sessionAdapterFor,
    streamSmoother,
    onConversationDelivery: (threadId) => {
      // 已提交的工具输出触发回读，展示内容仍由助理对话接口决定。
      void fetchAssistantConversation({ threadId, poll: true }).catch((error) => {
        console.warn('Failed to refresh assistant conversation after delivery:', error)
      })
    },
    processApprovalInStream: (event, threadId) => {
      const state = getThreadState(threadId)
      state.pendingInterrupt = pendingInterruptFromWaitpoint(event.waitpoint, threadId)
      return Boolean(state.pendingInterrupt)
    }
  })
  const stream = useAgentRunStream({
    getThreadState,
    sessionApiFor,
    inputPolicyFor,
    isThreadActive: (threadId) => observers.has(threadId),
    handlePublicEvent: (event, threadId) => {
      const result = handlePublicEvent(event, threadId)
      if (event.turn && event.session_id === threadId) {
        if (isCooperationCancellationEvent(event)) {
          // 单轮终态事件已确认持久取消，详情和历史暂不可用时也能展示结果。
          const turns = peekThreadState(threadId)?.settledCooperationTurns
          const turnId = event.turn_id
          if (turns && !turns.has(turnId)) {
            turns.set(turnId, { id: turnId, status: 'cancelled', current_run_id: event.yuxi.run_id })
          }
        }
        chatThreads.updateThreadSummary(threadId, {
          status: event.turn.status === 'queued' ? 'in_progress' : event.turn.status
        })
      }
      return result
    },
    readThreadDetail,
    refreshThreadHistory,
    reconcileTurnHistory,
    resetThreadExecution,
    streamSmoother,
    onScrollToBottom: (threadId) => notify('onScrollToBottom', { threadId }),
    onInterruptDetected: ({ threadId, turn }) => {
      void (async () => {
        const state = getThreadState(threadId)
        const turnId = state.currentTurnId
        const version = state.runStateVersion
        const waiting = turn || (turnId && (await sessionApiFor(threadId).getThreadTurn(threadId, turnId)))
        if (
          !isCurrentThreadState(threadId, state) ||
          state.currentTurnId !== turnId ||
          state.runStateVersion !== version ||
          waiting?.status !== 'requires_action'
        )
          return
        state.pendingInterrupt = pendingInterruptFromWaitpoint(waiting.yuxi.waitpoint, threadId)
      })().catch((error) => console.warn('Failed to restore Turn waitpoint:', error))
      void resumeQueuedInputs(threadId)
    },
    onTerminalDetected: (payload) => {
      const state = peekThreadState(payload.threadId)
      if (state) void readThreadDetail(payload.threadId, state).catch((error) => {
        console.warn('Failed to refresh Thread summary after settlement:', error)
      })
      void resumeQueuedInputs(payload.threadId)
      notify('onTerminalDetected', payload)
    },
    onRunStarted: ({ threadId }) => {
      chatThreads.updateThreadSummary(threadId, { status: 'in_progress' })
    }
  })
  const queue = useAgentInputQueue({
    getThreadState,
    pendingSends,
    sessionApiFor,
    inputPolicyFor,
    isCurrentThreadState,
    isThreadActive: (threadId) => observers.has(threadId),
    onInputConsumed: (threadId) => resumeActiveRunForThread(threadId, { fresh: true })
  })
  const resumeQueuedInputs = (threadId) =>
    once(`queue:${threadId}`, () => queue.resumeQueuedInputs(threadId))
  /** 摘要更新后等待旧恢复结束，再通过同一入口读取新的持久快照。 */
  const resumeActiveRunForThread = async (threadId, { fresh = false, initialHistory = null, cooperation = false } = {}) => {
    if (!threadId || !observers.has(threadId)) return false
    const state = getThreadState(threadId)
    const key = `resume:${threadId}`
    while ((initialHistory || fresh) && requests.has(key)) {
      try {
        await requests.get(key)
      } catch {
        /* 新请求负责重试。 */
      }
      if (!observers.has(threadId) || !isCurrentThreadState(threadId, state)) return false
    }
    return once(key, async () => {
      if (!isCurrentThreadState(threadId, state)) return false
      const lastSettled = cooperation ? cooperationSnapshots.get(threadId)?.settled : null
      if (!initialHistory && !lastSettled) return stream.resumeActiveRunForThread(threadId, { refreshHistory: fresh })
      // 摘要只复用实际恢复的状态；读取历史后轮次可能已推进。
      const onRestored = (turn) => {
        if (!isCurrentThreadState(threadId, state)) return
        const execution = turn?.yuxi
        if (execution?.waitpoint || execution?.cancellation_pending) return
        const running = ['in_progress', 'queued'].includes(turn?.status)
        const { current_run_id: runId, result_run_id: resultId } = execution || {}
        const run = execution?.runs?.find((run) => run.id === runId)
        const snapshot = executionSnapshot(turn?.id, running ? 'running' : turn?.status, runId, resultId, run?.status, null)
        const settled = isSettled(turn?.status) ? { id: turn.id, status: turn.status, current_run_id: runId, result_run_id: resultId } : null
        cooperationSnapshots.set(threadId, { snapshot, settled })
      }
      const version = state.runStateVersion
      const session = await readThreadDetail(threadId, state)
      if (!isCurrentThreadState(threadId, state) || state.runStateVersion !== version) return false
      if (!initialHistory) {
        // 摘要可能来自旧执行，已经读取的终态以当前持久详情为准。
        if (!state.currentTurnId && !state.isStreaming && sameExecution(lastSettled, session.yuxi.current_turn)) return false
        return stream.resumeActiveRunForThread(threadId, { refreshHistory: fresh, session, onRestored })
      }
      if (!sameExecution(initialHistory.current, session.yuxi.current_turn)) {
        // 新轮次的用户输入只在历史页提供正文，再按最新详情恢复订阅。
        await refreshThreadHistory(threadId)
        if (!isCurrentThreadState(threadId, state) || state.runStateVersion !== version) return false
        return stream.resumeActiveRunForThread(threadId, { onRestored })
      }
      // 打开已完整读取的旧终态不会产生新的流式完成事件。
      if (initialHistory.settled && !state.currentTurnId && !state.isStreaming) {
        onRestored(initialHistory.settled)
        return true
      }
      return stream.resumeActiveRunForThread(threadId, { session, onRestored })
    })
  }

  /** 提交冲突后从当前持久等待点恢复交互，不依赖状态面板的 checkpoint。 */
  const restoreThreadWaitpoint = async (threadId) => {
    const state = peekThreadState(threadId)
    await resumeActiveRunForThread(threadId, { fresh: true })
    if (!state || !isCurrentThreadState(threadId, state) || !state.pendingInterrupt?.waitpointId) {
      throw new Error('当前轮次没有可恢复的等待点')
    }
  }

  /** 轨迹读公开历史，助理主对话读交付记录，两者共用会话身份和运行状态。 */
  const loadThread = (threadId, { fresh = false, sessionKind, assistant = false, fullTrace = false } = {}) => {
    if (!threadId || !observers.has(threadId)) return Promise.resolve(false)
    const state = getThreadState(threadId)
    const kind = sessionKind === undefined && !assistant
      ? (state.sessionKind || SESSION_KINDS.AGENT)
      : normalizeSessionKind(sessionKind, assistant)
    state.sessionKind = kind
    const isConversation = !fullTrace && Boolean(sessionAdapters[kind].conversation)
    const readyKey = isConversation ? 'conversationReady' : 'readingReady'
    const loadingKey = isConversation ? 'conversationReading' : 'readingLoading'
    const errorKey = isConversation ? 'conversationError' : 'readingError'
    if (state[readyKey] && !fresh) return Promise.resolve(true)
    return once(`${isConversation ? 'conversation-reading' : 'reading'}:${threadId}`, async () => {
      const historyLoaded = isConversation ? state.conversationLoaded : state.historyLoaded
      const readHistory = !historyLoaded || (!state[readyKey] && state[errorKey])
      state[loadingKey] = true
      state[errorKey] = null
      try {
        const version = state.runStateVersion
        // 初始化失败后重读会话窗口，补上期间提交的新输入。
        if (isConversation && (readHistory || fresh)) {
          await Promise.all([
            fetchAssistantConversation({ threadId, fresh }),
            readThreadDetail(threadId, state)
          ])
        }
        const initialHistory = !isConversation && readHistory
          ? await readLatestWindow(threadId, true)
          : null
        if (!isCurrentThreadState(threadId, state)) return false
        await resumeActiveRunForThread(threadId, {
          fresh: !isConversation && fresh && state[readyKey],
          initialHistory: state.runStateVersion === version ? initialHistory : null
        })
        if (!isCurrentThreadState(threadId, state)) return false
        await resumeQueuedInputs(threadId)
        if (!isCurrentThreadState(threadId, state)) return false
        state[readyKey] = true
        return true
      } catch (error) {
        if (isCurrentThreadState(threadId, state)) state[errorKey] = error
        throw error
      } finally {
        if (isCurrentThreadState(threadId, state)) state[loadingKey] = false
      }
    })
  }

  /** 摘要只触发已打开成员回读详情，不覆盖共享运行事实。 */
  const reconcileCooperationSessions = async (sessions) => {
    await Promise.all(sessions.map(async (session) => {
      const threadId = session.session_id
      if (!observers.has(threadId)) return
      const state = getThreadState(threadId)
      const snapshot = executionSnapshot(
        session.turn_id, session.turn_status, session.current_run_id, session.result_run_id,
        session.run_status, session.waiting_for
      )
      await once(`cooperation:${threadId}`, async () => {
        try {
          const opening = !state.readingReady && requests.get(`reading:${threadId}`)
          // 首次历史后还会读队列。其余摘要即使执行没变，也要发现新排队的 Input。
          if (!opening || !(await opening.catch(() => false))) await resumeQueuedInputs(threadId)
          if (!isCurrentThreadState(threadId, state)) return
          const applied = cooperationSnapshots.get(threadId)
          if (applied?.snapshot === snapshot) return
          if (!(await resumeActiveRunForThread(threadId, { fresh: true, cooperation: true }))) return
          if (isCurrentThreadState(threadId, state) && cooperationSnapshots.get(threadId) === applied) {
            cooperationSnapshots.set(threadId, { snapshot })
          }
        } catch (error) {
          console.warn('Failed to reconcile cooperation member:', error)
        }
      })
    }))
  }

  /** 最后一个消费者释放时终止观察；读取视图和在途提交共享同一状态。 */
  const observeThread = (threadId, observer, { sessionKind, assistant = false } = {}) => {
    if (!threadId) return () => {}
    if (!observers.has(threadId)) observers.set(threadId, new Set())
    const listeners = observers.get(threadId)
    listeners.add(observer)
    const state = getThreadState(threadId)
    state.sessionKind = sessionKind === undefined && !assistant
      ? (state.sessionKind || SESSION_KINDS.AGENT)
      : normalizeSessionKind(sessionKind, assistant)
    return () => {
      listeners.delete(observer)
      if (listeners.size || observers.get(threadId) !== listeners) return
      observers.delete(threadId)
      cooperationSnapshots.delete(threadId)
      historyReads.delete(threadId)
      cleanupThreadState(threadId)
      delete threadRuns.value[threadId]
      delete historyPages[threadId]
      delete conversationPages[threadId]
      delete conversationSnapshots[threadId]
      for (const key of requests.keys()) {
        if (key.endsWith(`:${threadId}`)) requests.delete(key)
      }
    }
  }
  /** 身份切换使旧状态对象失效，迟到的历史、恢复和事件不能写入新身份。 */
  const clearRuntime = () => {
    for (const id of Object.keys(chatState.threadStates)) cleanupThreadState(id)
    threadRuns.value = {}
    for (const id of Object.keys(historyPages)) delete historyPages[id]
    for (const id of Object.keys(conversationPages)) delete conversationPages[id]
    for (const id of Object.keys(conversationSnapshots)) delete conversationSnapshots[id]
    for (const id of Object.keys(pendingSends)) delete pendingSends[id]
    observers.clear()
    cooperationSnapshots.clear()
    historyReads.clear()
    requests.clear()
  }
  watch(() => user.token, clearRuntime, { flush: 'sync' })
  onScopeDispose(clearRuntime)
  return {
    threadMessages,
    threadRuns,
    historyPages,
    conversationMessages,
    conversationRuns,
    conversationPages,
    pendingSends,
    getThreadState,
    peekThreadState,
    sessionApiFor,
    sessionAdapterFor,
    inputPolicyFor,
    timelinePolicyFor,
    applyThreadDetail,
    applyThreadViewed,
    isCurrentThreadState,
    resetThreadExecution,
    fetchAssistantConversation,
    fetchAgentState,
    restoreThreadWaitpoint,
    loadThread,
    loadOlderHistory,
    refreshThreadHistory,
    reconcileTurnHistory,
    observeThread,
    startRunStream: stream.startRunStream,
    requestTurnCancellation: stream.requestTurnCancellation,
    resumeActiveRunForThread,
    resumeQueuedInputs,
    reconcileCooperationSessions,
    startInputMonitor: queue.startInputMonitor,
    cancelInput: queue.cancelInput,
    promoteInput: queue.promoteInput,
    continueQueue: queue.continueQueue
  }
})

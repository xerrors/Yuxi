<template>
  <div
    ref="chatMainRef"
    class="chat-main"
    :class="{ 'is-loading-history': earlierMessagesLoading }"
    @scroll.passive="handleWorkspaceScroll"
  >
    <div v-if="isLoadingMessages" class="session-loading" role="status" aria-label="正在加载对话">
      <a-spin aria-hidden="true" />
    </div>
    <div
      class="chat-box"
    :class="{ 'assistant-conversation': conversationMode && historyLoaded, 'is-positioned': positioned }"
    >
      <slot
        v-if="(!conversationMode || historyLoaded) && !isLoadingMessages && !replyLoading && !messageGroupRows.length"
        name="empty"
      />
      <button
        v-if="!traceTurnId && hasEarlierMessages"
        type="button"
        class="history-load-btn"
        :disabled="historyPages[threadId]?.loading || earlierMessagesLoading"
        :aria-busy="historyPages[threadId]?.loading || earlierMessagesLoading"
        @click="loadEarlierMessages"
      >
        {{ earlierMessagesLabel }}
      </button>
      <div v-for="row in messageGroupRows" :key="row.key" class="group-box">
        <div v-if="row.timeLabel" class="message-group-time">
          {{ row.timeLabel }}
        </div>
        <template v-for="(displayItem, itemIndex) in row.displayItems" :key="displayItem.key">
          <time v-if="displayItem.timeLabel" class="message-group-time" :datetime="displayItem.message.created_at">
            {{ displayItem.timeLabel }}
          </time>
          <div class="history-display-item" :data-history-key="displayItem.key">
            <InboxMailCard
              v-if="timelinePolicy.isInboxMessage(displayItem.message)"
              :letter="displayItem.message.letter"
            />
            <button
              v-else-if="timelinePolicy.isCreatedSessionMessage(displayItem.message)"
              type="button"
              class="created-session-bubble"
              :data-session-id="displayItem.message.session.id"
              :aria-label="`查看新建对话：${displayItem.message.session.name}`"
              @click="emit('open-session', displayItem.message.session.id)"
            >
              <MessageSquarePlus :size="16" aria-hidden="true" />
              <span class="created-session-label">新建对话</span>
              <span class="created-session-name" :title="displayItem.message.session.name">{{ displayItem.message.session.name }}</span>
              <ArrowUpRight :size="14" aria-hidden="true" />
            </button>
            <AgentMessageComponent
              v-else-if="displayItem.type === 'message'"
              :message="displayItem.message"
              :thread-id="threadId"
              :is-processing="isDisplayMessageProcessing(row.group, displayItem)"
              :show-refs="row.showMessageActions && displayItem.message.isLast && displayItem.message.status === 'finished' ? ['copy', 'sources'] : false"
              :hide-tool-calls="true"
              :show-sending="!conversationMode"
              :mention="mentionConfig"
              :widget-action="widgetAction"
              :widgets-disabled="row.group.status === 'streaming' || widgetActionsDisabled"
              @open-refs="emit('open-refs', $event)"
              @open-session="emit('open-session', $event)"
              @open-preview="emit('open-preview', $event)"
            >
            </AgentMessageComponent>
            <ToolCallsGroupComponent
              v-else-if="!conversationMode && displayItem.type === 'tool-group'"
              :tool-calls="displayItem.toolCalls"
              :entries="displayItem.entries"
              :cooperation-view="cooperationView"
              :is-active="isToolGroupActive(row.group, itemIndex, row.displayItems)"
            />
            <RunProcessGroupComponent
              v-else-if="!conversationMode"
              :items="displayItem.items"
              :cooperation-view="cooperationView"
              :duration-ms="displayItem.durationMs"
              :widgets-disabled="row.group.status === 'streaming' || widgetActionsDisabled"
              :mention="mentionConfig"
              :widget-action="widgetAction"
            />
            <div
              v-if="conversationMode && deliveryLabel(displayItem.message)"
              class="delivery-status"
              :class="{
                'delivery-status-user': displayItem.message.type === 'human',
                'delivery-status-failed': displayItem.message.delivery.status === 'failed'
              }"
            >
              {{ deliveryLabel(displayItem.message) }}
              <span v-if="displayItem.message.delivery.error && displayItem.message.delivery.status === 'failed'">
                · {{ displayItem.message.delivery.error }}
              </span>
            </div>
          </div>
        </template>
        <RunFailureNotice
          v-if="row.group.run?.status === 'failed'"
          :error-message="row.group.run.error_message"
        />
        <div
          v-else-if="row.runNotice"
          class="chat-inline-notice"
          :class="{ 'is-terminal': row.runNotice.stopped }"
        >
          {{ row.runNotice.message }}
        </div>
        <AgentArtifactsCard
          v-if="row.artifacts.length && row.settled"
          :artifacts="row.artifacts"
          :thread-id="threadId"
          @saved="emit('artifact-saved', $event)"
          @open-preview="emit('open-preview', $event)"
        />
        <!-- 显示对话最后一个消息使用的模型 -->
        <RefsComponent
          v-if="row.showMessageActions"
          :thread-id="threadId"
          :message="row.lastMessage"
          :run="getMessageRun(row.lastMessage)"
          :show-refs="['model', 'copy', 'sources']"
          :is-latest-message="false"
          :sources="getMessageGroupSources(row.group)"
          @open-refs="emit('open-refs', $event)"
        />
      </div>

      <div v-if="readingError" class="thread-reading-error" role="alert">
        <span>{{ traceTurnId ? '此事件的处理轨迹读取失败，请重试。' : '对话读取失败，请重试。' }}</span>
        <button type="button" :disabled="readingLoading" @click="retry">
          {{ readingLoading ? '正在重试…' : traceTurnId ? '重新读取轨迹' : '重新读取对话' }}
        </button>
      </div>
      <p v-if="traceTurnId && traceRead === 'ready' && !messageGroupRows.length" role="status">此事件尚无处理记录。</p>
      <slot name="status" />
    </div>
    <slot />
  </div>
</template>

<script setup>
import {
  computed,
  provide,
  ref,
  toRef,
  watch,
  nextTick,
  onMounted,
  onUnmounted,
  onActivated,
  onDeactivated
} from 'vue'
import { ArrowUpRight, MessageSquarePlus } from '@lucide/vue'
import { useUserStore } from '@/modules/identity'
import InboxMailCard from './InboxMailCard.vue'
import AgentMessageComponent from './AgentMessageComponent.vue'
import RunFailureNotice from './RunFailureNotice.vue'
import RefsComponent from './RefsComponent.vue'
import ToolCallsGroupComponent from './ToolCallsGroupComponent.vue'
import RunProcessGroupComponent from './RunProcessGroupComponent.vue'
import AgentArtifactsCard from './AgentArtifactsCard.vue'
import { useSessionRuntimeStore } from '../model/sessionRuntime'
import { SESSION_KINDS } from '../model/sessionAdapter'
import { useThreadMessageProjection } from '../model/threadMessageProjection'
import { ScrollController } from '../model/scrollController'
import { getMessageRunId } from '../model/messageDebug'
import { MessageProcessor } from '../model/messageProcessor'
import {
  getRunStatusNotice,
  isCooperationWaitRun,
  isRunGroupSettled as isRunGroupExecutionSettled
} from '../model/runProcessGrouping'
import { getMessageGroupDisplayItems } from '../model/messageGrouping'
import { normalizeToolCalls } from './tools/toolRegistry'
import { withCurrentSessionNames } from '../model/cooperationToolView'
import dayjs, { parseToShanghai } from '@/shared/lib/time'
import { useRefreshPolling } from '@/shared/lib/useRefreshPolling'

// 阅读消费共享事实；命令和输入业务由父层的事件与插槽承接。
const props = defineProps({
  threadId: { type: String, default: null },
  traceTurnId: { type: String, default: '' },
  sessionMode: { type: String, default: '' },
  active: { type: Boolean, default: true },
  pageVisible: { type: Boolean, default: true },
  loading: { type: Boolean, default: false },
  processing: { type: Boolean, default: false },
  replyLoading: { type: Boolean, default: false },
  suppressRefs: { type: Boolean, default: false },
  mentionConfig: { type: Object, default: null },
  cooperationView: { type: Object, default: null },
  knowledgeBases: { type: Array, default: () => [] },
  widgetAction: { type: Function, default: null },
  widgetActionsDisabled: { type: Boolean, default: true }
})
const emit = defineEmits(['loaded', 'terminal', 'open-refs', 'open-session', 'artifact-saved', 'open-preview'])
const user = useUserStore()
const runtime = useSessionRuntimeStore()
const currentChatId = computed(() => user.isLoggedIn ? props.threadId : null)
const conversationMode = computed(() => props.sessionMode === 'conversation')
// 只读轨迹和主对话可同时观察同一会话。轨迹只选择读取范围，沿用主对话的提交身份。
const readingOptions = computed(() => props.traceTurnId || props.sessionMode === 'trace'
  ? { fullTrace: true }
  : { sessionKind: conversationMode.value ? SESSION_KINDS.ASSISTANT : SESSION_KINDS.AGENT })
const timelinePolicy = computed(() => runtime.timelinePolicyFor(currentChatId.value, conversationMode.value))
const deliveryLabel = (message) => timelinePolicy.value.deliveryLabel(message)
const state = computed(() => runtime.getThreadState(currentChatId.value))
const activated = ref(true)
const documentVisible = ref(typeof document === 'undefined' || document.visibilityState === 'visible')
const workspaceActive = computed(() => props.active && activated.value && user.isLoggedIn)
const pageVisible = computed(() => props.pageVisible && documentVisible.value)
const traceRead = ref('loading')
const readingLoading = computed(() => props.traceTurnId
  ? traceRead.value === 'loading'
  : state.value?.[conversationMode.value ? 'conversationReading' : 'readingLoading'])
const readingError = computed(() => props.traceTurnId
  ? traceRead.value === 'error'
  : state.value?.[conversationMode.value ? 'conversationError' : 'readingError'])
const historyLoaded = computed(() => props.traceTurnId
  ? traceRead.value === 'ready'
  : state.value?.[conversationMode.value ? 'conversationLoaded' : 'historyLoaded'])
const isLoadingMessages = computed(() => props.loading || Boolean(readingLoading.value && !historyLoaded.value))
const isProcessing = computed(() => props.processing || Boolean(state.value?.isStreaming))
const availableKnowledgeBases = toRef(props, 'knowledgeBases')
provide('getAgentThreadState', runtime.getThreadState)
const historyPages = computed(() => conversationMode.value ? runtime.conversationPages : runtime.historyPages)
const hasEarlierMessages = computed(() => historyPages.value[currentChatId.value]?.hasMore)
const { runGroups: allRunGroups, currentThreadRuns } = useThreadMessageProjection(currentChatId, () => conversationMode.value)
const runGroups = computed(() => {
  if (!props.traceTurnId) return allRunGroups.value
  return traceRead.value === 'ready' ? allRunGroups.value.filter(group => group.run?.turn_id === props.traceTurnId) : []
})
const currentRunById = computed(() => new Map(currentThreadRuns.value.map((run) => [run.id, run])))
const getMessageRun = (message) => currentRunById.value.get(getMessageRunId(message)) || null
const shouldSuppressRefsForApproval = () => props.suppressRefs || Boolean(state.value?.pendingInterrupt)
const isRunGroupSettled = (group) =>
  isRunGroupExecutionSettled(runGroups.value, group, isProcessing.value || props.replyLoading)

/** 间隔超过一小时时，在新用户消息上方显示发送时间。 */
const getMessageGroupTimeLabel = (group, previousGroup) => {
  const sentAt = group.messages.find((message) => message.type === 'human')?.created_at
  const finishedAt = getMessageRun(
    previousGroup?.messages.findLast((message) => message.type === 'ai')
  )?.timing?.finished_at
  if (!sentAt || !finishedAt) return ''

  // 历史消息的无时区时间来自 PostgreSQL UTC，不能按浏览器本地时间解析。
  const sentTime = dayjs.utc(sentAt)
  const finishedTime = dayjs.utc(finishedAt)
  if (!sentTime.isValid() || !finishedTime.isValid()) return ''
  if (sentTime.valueOf() - finishedTime.valueOf() <= 60 * 60 * 1000) return ''

  return formatTimelineTime(parseToShanghai(sentTime.valueOf()))
}

/** 以北京时间显示分隔，跨年也保留时分。 */
function formatTimelineTime(displayTime) {
  const today = parseToShanghai(Date.now())
  if (displayTime.isSame(today, 'day')) return displayTime.format(conversationMode.value ? 'HH:mm' : '今天 HH:mm')
  if (displayTime.isSame(today.subtract(1, 'day'), 'day')) {
    return displayTime.format('昨天 HH:mm')
  }
  return displayTime.format(displayTime.isSame(today, 'year') ? 'MM-DD HH:mm' : 'YYYY-MM-DD HH:mm')
}

const messageGroupRows = computed(() => {
  // 助理可主动发送消息，一次运行也能有多次交付。按可见顺序跨组比较。
  let previousTime = null
  return runGroups.value.map((group, index) => {
    const displayItems = getDisplayItems(group)
    for (const item of displayItems) {
      if (item.message) item.message = withCurrentSessionNames(item.message, props.cooperationView?.memberNames)
    }
    if (conversationMode.value) {
      for (const item of displayItems) {
        const createdAt = item.message?.created_at
        if (!createdAt) continue
        const time = parseToShanghai(dayjs.utc(createdAt).valueOf())
        if (!time?.isValid()) continue
        if (!timelinePolicy.value.isInboxMessage(item.message) &&
          (!previousTime || time.diff(previousTime, 'minute') >= 10 || !time.isSame(previousTime, 'day'))) {
          item.timeLabel = formatTimelineTime(time)
        }
        previousTime = time
      }
    }
    const { run } = group
    const turn = isCooperationWaitRun(run)
      ? state.value?.settledCooperationTurns.get(run.turn_id) ?? state.value?.detail?.yuxi.current_turn
      : null
    const runNotice = getRunStatusNotice(run, displayItems.length > 0, turn)
    const lastMessage = getLastMessage(group)
    const settled = Boolean(lastMessage) && group.status !== 'streaming' && !shouldSuppressRefsForApproval() && isRunGroupSettled(group)
    const hasAnswer = Boolean(MessageProcessor.parseAssistantMessageBody(lastMessage).content)
    return {
      key:
        group.displayKey ||
        group.run?.id ||
        (group.status === 'streaming' ? 'ongoing-message-group' : `history-${index}`),
      group,
      timeLabel: conversationMode.value ? '' : getMessageGroupTimeLabel(group, runGroups.value[index - 1]),
      displayItems,
      runNotice,
      lastMessage,
      settled,
      showMessageActions: !conversationMode.value && settled && hasAnswer && !runNotice?.stopped,
      artifacts: MessageProcessor.extractArtifactsFromMessageGroup(group)
    }
  })
})

const getMessageToolCalls = (message) => normalizeToolCalls(message?.tool_calls)

const getDisplayItems = (group) =>
  getMessageGroupDisplayItems(group, {
    enrichToolCalls: getMessageToolCalls,
    runTiming: group.processTiming || getMessageRun(getLastMessage(group))?.timing,
    collapseIntermediate: group?.status !== 'streaming' && isRunGroupSettled(group)
  })

const isDisplayMessageProcessing = (group, displayItem) => {
  return (
    displayItem?.type === 'message' &&
    props.replyLoading &&
    group?.status === 'streaming' &&
    displayItem.sourceIndex === group.messages.length - 1
  )
}

const isToolGroupActive = (group, itemIndex, displayItems) => {
  return (
    props.replyLoading && group?.status === 'streaming' && itemIndex === displayItems.length - 1
  )
}

const getLastMessage = (group) => {
  if (!group?.messages?.length) return null
  for (let i = group.messages.length - 1; i >= 0; i--) {
    if (group.messages[i].type === 'ai') return group.messages[i]
  }
  return null
}

const getMessageGroupSources = (group) => {
  return MessageProcessor.extractSourcesFromMessageGroup(group, availableKnowledgeBases.value)
}

const chatMainRef = ref(null)
const scrollController = new ScrollController(() =>
  workspaceActive.value ? chatMainRef.value : null
)
let retainedScrollTop = 0
let readingGeneration = 0
const earlierMessagesLoading = ref(false)
const earlierMessagesError = ref(false)
const earlierMessagesLabel = computed(() => {
  if (historyPages.value[currentChatId.value]?.loading || earlierMessagesLoading.value) {
    return '正在加载更早消息…'
  }
  return earlierMessagesError.value ? '加载失败，点击重试' : '加载更早消息'
})

/** 追加历史后按可见消息恢复位置，保留请求期间用户的滚动。 */
const loadEarlierMessages = async () => {
  const threadId = currentChatId.value
  const container = chatMainRef.value
  const paging = historyPages.value[threadId]
  if (
    !container ||
    props.traceTurnId ||
    !workspaceActive.value ||
    !pageVisible.value ||
    isLoadingMessages.value ||
    !hasEarlierMessages.value ||
    paging.loading ||
    earlierMessagesLoading.value
  ) {
    return
  }
  const generation = readingGeneration
  earlierMessagesLoading.value = true
  earlierMessagesError.value = false
  scrollController.disableAutoScroll()
  scrollController.cancelPendingScrolls()
  const anchor = [...container.querySelectorAll('.history-display-item')].find(
    (element) => element.getBoundingClientRect().bottom > container.getBoundingClientRect().top
  )
  const anchorKey = anchor?.dataset.historyKey
  const anchorTop = anchor?.getBoundingClientRect().top
  const previousHeight = container.scrollHeight
  const previousScrollTop = container.scrollTop
  try {
    if (conversationMode.value) await runtime.fetchAssistantConversation({ threadId, more: true })
    else await runtime.loadOlderHistory(threadId)
    await nextTick()
    if (
      generation !== readingGeneration ||
      currentChatId.value !== threadId ||
      chatMainRef.value !== container ||
      !workspaceActive.value
    ) {
      return
    }
    const currentAnchor = anchor?.isConnected
      ? anchor
      : [...container.querySelectorAll('.history-display-item')].find(
          (element) => element.dataset.historyKey === anchorKey
        )
    const offset = currentAnchor
      ? currentAnchor.getBoundingClientRect().top -
        anchorTop +
        container.scrollTop -
        previousScrollTop
      : container.scrollHeight - previousHeight
    container.scrollTop += offset
    retainedScrollTop = container.scrollTop
  } catch {
    // Runtime 已提供错误提示；停止自动重试，交由用户点击恢复。
    if (generation === readingGeneration) earlierMessagesError.value = true
  } finally {
    if (generation === readingGeneration) earlierMessagesLoading.value = false
  }
}

const handleWorkspaceScroll = () => {
  if (!workspaceActive.value) return
  if (scrollController.hasLayoutChanged()) return
  const scrollTop = chatMainRef.value?.scrollTop || 0
  const scrollingUp = scrollTop < retainedScrollTop
  retainedScrollTop = scrollTop
  scrollController.handleScroll()
  if (scrollingUp && scrollTop <= 600 && !earlierMessagesError.value) {
    void loadEarlierMessages()
  }
}

let resizeObserver = null
let readyTimer = null
let releaseView = () => {}
let threadGeneration = 0
let loadingPromise = null
const positioned = ref(false)

// 主聊天消息早于运行和队列状态返回。DOM 更新后立即贴底，避免先绘制旧消息或稍后打断阅读。
watch(
  [chatMainRef, currentChatId, () => user.token, conversationMode, historyLoaded, workspaceActive, pageVisible],
  () => {
    const container = chatMainRef.value
    if (!conversationMode.value || positioned.value || !historyLoaded.value) return
    if (!workspaceActive.value || !pageVisible.value || !container) return
    scrollController.scrollContainerToBottom(container)
    retainedScrollTop = container.scrollTop
    positioned.value = true
  },
  { flush: 'post' }
)

/** 暂停布局工作；隐藏视口仍持有共享历史与订阅。 */
function stopLayout() {
  readingGeneration += 1
  earlierMessagesLoading.value = false
  clearTimeout(readyTimer)
  resizeObserver?.disconnect()
  resizeObserver = null
  scrollController.cleanup()
}

/** 布局稳定后再记录字符锚点，输入插槽高度变化也属于阅读布局。 */
function observeLayout() {
  clearTimeout(readyTimer)
  resizeObserver?.disconnect()
  if (!workspaceActive.value || !chatMainRef.value) return
  if (typeof ResizeObserver === 'undefined') return
  let ready = false
  resizeObserver = new ResizeObserver(() => {
    if (earlierMessagesLoading.value) return
    if (conversationMode.value ? !positioned.value : !ready) return
    scrollController.handleResize()
    retainedScrollTop = chatMainRef.value?.scrollTop || 0
  })
  resizeObserver.observe(chatMainRef.value)
  for (const child of chatMainRef.value.children) resizeObserver.observe(child)
  readyTimer = setTimeout(() => {
    ready = true
    scrollController.rememberReadingPosition()
  }, 50)
}

/** 首次定位完成后通知输入区；输入准备独立于阅读。 */
const load = (fresh = false) => {
  const threadId = currentChatId.value
  if (!workspaceActive.value || !threadId) return Promise.resolve(false)
  if (loadingPromise) return loadingPromise
  const generation = threadGeneration
  const token = user.token
  const loadCurrentMode = () => currentChatId.value === threadId && user.token === token ? load(fresh) : false
  const promise = (async () => {
    if (props.traceTurnId) {
      traceRead.value = 'loading'
      try {
        const turn = await runtime.reconcileTurnHistory(threadId, props.traceTurnId, { fullTrace: true })
        if (generation !== threadGeneration) return false
        if (turn?.id !== props.traceTurnId) throw new Error('未找到此事件的处理轮次')
        traceRead.value = 'ready'
        return true
      } catch (error) {
        if (generation === threadGeneration) traceRead.value = 'error'
        throw error
      }
    }
    const loaded = await runtime.loadThread(threadId, { fresh, ...readingOptions.value })
    if (generation !== threadGeneration) return loadCurrentMode()
    if (!loaded) return false
    if (!conversationMode.value && !positioned.value && workspaceActive.value) {
      positioned.value = true
      await nextTick()
      if (generation === threadGeneration && workspaceActive.value) {
        await scrollController.scrollToBottomStaticForce()
      }
    }
    if (generation !== threadGeneration) return false
    emit('loaded', { threadId })
    return true
  })()
  loadingPromise = promise
  void promise.finally(() => {
    if (loadingPromise === promise) loadingPromise = null
  }).catch(() => {})
  return promise
}
const retry = () => { void load(true).catch(() => {}) }

watch(
  [currentChatId, () => user.token, workspaceActive, pageVisible, conversationMode],
  ([threadId, token, active, visible, mode], [previousId, previousToken, wasActive, , previousMode] = []) => {
    // 快速隐藏可先于 scroll 事件，停用前直接保存真实位置。
    if (wasActive && chatMainRef.value) retainedScrollTop = chatMainRef.value.scrollTop
    stopLayout()
    const threadChanged = threadId !== previousId || token !== previousToken
    const changed = threadChanged || mode !== previousMode
    if (changed) {
      threadGeneration++
      loadingPromise = null
      positioned.value = false
      earlierMessagesError.value = false
      retainedScrollTop = 0
      scrollController.enableAutoScroll()
    }
    if (threadChanged) {
      releaseView()
      releaseView = threadId ? runtime.observeThread(threadId, {
        traceTurnId: props.traceTurnId,
        onTerminalDetected: (event) => emit('terminal', event),
        onScrollToBottom() {
          if (workspaceActive.value && pageVisible.value) scrollController.scrollToBottom()
        }
      }, readingOptions.value) : () => {}
    }
    if (!active || !visible) return
    const generation = readingGeneration
    nextTick(() => {
      if (generation !== readingGeneration) return
      if (chatMainRef.value) chatMainRef.value.scrollTop = retainedScrollTop
      observeLayout()
    })
    void load(!changed).catch(() => {})
  },
  { immediate: true, flush: 'sync' }
)
watch(
  runGroups,
  () => {
    if (workspaceActive.value && pageVisible.value && isProcessing.value) scrollController.scrollToBottom()
  },
  { flush: 'post' }
)
useRefreshPolling(
  () => conversationMode.value && workspaceActive.value && pageVisible.value && historyLoaded.value && currentChatId.value,
  threadId => runtime.fetchAssistantConversation({ threadId, poll: true }),
  4000
)
const updateVisibility = () => { documentVisible.value = document.visibilityState === 'visible' }
onMounted(() => {
  observeLayout()
  document.addEventListener('visibilitychange', updateVisibility)
})
onActivated(() => {
  activated.value = true
})
onDeactivated(() => {
  activated.value = false
})
onUnmounted(() => {
  threadGeneration++
  releaseView()
  stopLayout()
  document.removeEventListener('visibilitychange', updateVisibility)
})

defineExpose({
  refresh: () => load(true),
  element: chatMainRef,
  scrollToBottom: (force = false) => scrollController.scrollToBottom(force)
})
</script>

<style lang="less" scoped>
.thread-reading-error {
  display: flex;
  justify-content: center;
  align-items: center;
  gap: 12px;
  padding: 16px;
  color: var(--gray-700);
}
.thread-reading-error button {
  color: var(--main-color);
  background: var(--main-10);
  border: 1px solid var(--main-20);
  border-radius: 6px;
  padding: 6px 10px;
  cursor: pointer;
}

.session-loading {
  position: absolute;
  top: calc(var(--chat-top-inset, 0px) + 8px);
  left: 50%;
  transform: translateX(-50%);
  z-index: 2;
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 6px 10px;
  background: var(--gray-0);
  border: 1px solid var(--gray-150);
  border-radius: 8px;
  box-shadow: 0 1px 4px var(--shadow-2);
  pointer-events: none;

  :deep(.ant-spin) {
    display: flex;
    line-height: 1;
  }
}

.chat-box {
  width: 100%;
  max-width: 800px;
  margin: 0 auto;
  flex-grow: 1;
  padding: 1rem 2rem;
  display: flex;
  flex-direction: column;
}

.group-box,
.history-display-item {
  display: flex;
  flex-direction: column;
}

.delivery-status {
  display: block;
  padding: 0 8px;
  margin: 4px 0 10px;
  color: var(--color-text-secondary);
  font-size: 12px;
  line-height: 1.6;

  &.delivery-status-user {
    align-self: flex-end;
    text-align: right;
  }

  &.delivery-status-failed {
    color: var(--color-error-700);
  }
}

@media (prefers-reduced-motion: no-preference) {
  .assistant-conversation {
    animation: conversation-in 180ms ease-out;
  }

  // 首屏定位后才为末尾新气泡淡入。回执和正式记录沿用原节点，不重播或改变位置。
  .assistant-conversation.is-positioned > .group-box:nth-last-child(1 of .group-box) > .history-display-item:last-child {
    transition: opacity 140ms ease-out;

    @starting-style {
      opacity: 0.65;
    }
  }
}

@keyframes conversation-in {
  from { opacity: 0; }
  to { opacity: 1; }
}

// 悬浮整个 Run 分组时显示 refs 行中的时间
.group-box:hover {
  :deep(.refs .time-entry) {
    opacity: 1;
    visibility: visible;
  }
}

.message-group-time {
  margin: 24px 0 16px;
  color: var(--color-text-secondary);
  font-size: 13px;
  line-height: 1.6;
  text-align: center;
}

.chat-inline-notice {
  display: flex;
  justify-content: center;
  padding: 6px 16px 12px;
  color: var(--gray-500);
  font-size: 12px;
  line-height: 1.6;
  text-align: center;

  &.is-terminal {
    color: var(--color-text-secondary);
    font-weight: 500;
  }
}

.history-load-btn {
  display: flex;
  justify-content: center;
  align-items: center;
  padding: 4px 7px;
  min-height: 40px;
  border-radius: 6px;
  font-size: 14px;
  line-height: 20px;
  transition: background-color 0.3s;
  flex-shrink: 0;

  &:hover:not(:disabled) {
    background-color: var(--gray-100);
  }
  color: var(--color-text-secondary);

  &:disabled {
    cursor: wait;
  }

  &:focus-visible {
    outline: 2px solid var(--main-color);
    outline-offset: 2px;
  }
}

.chat-main {
  flex: 1 1 0;
  display: flex;
  flex-direction: column;
  overflow-y: auto; /* Scroll is here now */
  padding-top: var(--chat-top-inset, 0px);
  scroll-padding-top: var(--chat-top-inset, 0px);
  overflow-anchor: none; /* 阅读位置由会话滚动控制器补偿。 */
  position: relative;
  transition:
    flex-basis 0.3s cubic-bezier(0.4, 0, 0.2, 1),
    margin-right 0.3s cubic-bezier(0.4, 0, 0.2, 1),
    padding-right 0.24s cubic-bezier(0.16, 1, 0.3, 1),
    width 0.3s cubic-bezier(0.4, 0, 0.2, 1);
  min-width: 0; /* Prevent flex item from overflowing */

  scrollbar-width: none;
}

.history-load-btn {
  border: 0;
  background: transparent;
  cursor: pointer;
}
.created-session-bubble {
  display: inline-flex; align-items: center; gap: 8px;
  align-self: flex-start; width: fit-content; max-width: min(100%, 360px); min-height: 32px;
  margin: 4px 0; padding: 5px 8px;
  border: 1px solid var(--border-surface); border-radius: 6px;
  background: var(--gray-25); color: var(--color-text); font: inherit;
  font-size: 13px; line-height: 1.5; text-align: left; cursor: pointer;
  svg, .created-session-label { flex-shrink: 0; color: var(--color-text-secondary); }
  &:hover { background: var(--gray-50); border-color: var(--border-surface-hover); }
  &:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
}
.created-session-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; font-weight: 500; }
</style>

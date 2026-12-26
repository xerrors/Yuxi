<template>
  <div class="chat-container" :class="{ 'assistant-mode': effectiveAssistantMode }">
    <div
      class="chat"
      ref="workspaceChatRef"
      :class="{
        'has-file-panel': isFilePanelOpen,
        'has-maximized-panel': isFilePanelOpen && isAgentPanelMaximized,
        'has-workspace-navigation': hasWorkspaceNavigation,
        'is-resizing-file-panel': isResizing
      }"
      :style="{ '--file-panel-width': filePanelWidthStyle }"
    >
      <SessionWorkspaceHeader
        v-if="!isAgentPanelMaximized"
        :class="{ 'has-active-thread': !!currentChatId, 'workspace-header': hasWorkspaceNavigation }"
      >
        <template #left>
          <slot v-if="hasWorkspaceNavigation" name="workspace-navigation" :compact="isFilePanelOpen" />
          <template v-else>
            <slot name="header-left" />
            <div v-if="!assistantName && currentSessionTitle && currentSessionTitle !== '新的对话'" class="session-title">
              {{ currentSessionTitle }}
            </div>
          </template>
        </template>
        <template #right>
          <button
            v-if="showStateEntry"
            type="button"
            class="agent-nav-btn agent-state-btn state-entry-btn"
            ref="mainStateTriggerRef"
            :class="{ active: entryOpen }"
            :title="`查看${entryTitle}`"
            :aria-label="entryTitle"
            :aria-expanded="entryOpen"
            :aria-controls="statePanelId"
            @click.stop="toggleStatePanel"
          >
            <component :is="hasOptions ? SlidersHorizontal : Gauge" size="16" class="nav-btn-icon" aria-hidden="true" />
            <span v-if="!hasOptions" class="hide-text">{{ statePanelTitle }}</span>
          </button>
          <button
            v-if="showFileEntry && (hasWorkspaceNavigation || !isFilePanelOpen)"
            type="button"
            class="agent-nav-btn agent-state-btn file-entry-btn"
            ref="filePanelTriggerRef"
            :class="{ active: isFilePanelOpen }"
            :title="filePanelToggleLabel"
            :aria-label="filePanelToggleLabel"
            :aria-expanded="isFilePanelOpen"
            aria-controls="agent-file-panel"
            @click.stop="toggleAgentPanel"
          >
            <PanelRight size="16" class="nav-btn-icon" aria-hidden="true" />
          </button>
          <slot
            name="header-right"
            :side-active="sideActive"
            :is-file-panel-open="isFilePanelOpen"
            :is-state-panel-open="statePanelOpen"
            :has-active-thread="!!currentChatId"
            :toggle-agent-panel="toggleAgentPanel"
          />
        </template>
      </SessionWorkspaceHeader>

      <div v-if="!isAgentPanelMaximized && $slots['before-content']" class="chat-before-content">
        <slot name="before-content" />
      </div>

      <div
        ref="chatContentContainerRef"
        class="chat-content-container"
        :class="{
          'has-file-panel': isFilePanelOpen,
          'has-embedded-state': statePanelOpen && statePanelPlacement.mode === 'embedded'
        }"
      >
        <!-- Main Chat Area -->
        <Teleport defer :to="`#${mainChatPanelId}`" :disabled="!isAgentPanelMaximized">
          <SessionThreadView
            ref="mainThread"
            :active="mainThreadVisible"
            :page-visible="pageVisible"
            :is-new-session="isNewSession"
            :initial-project-id="initialProjectId"
            :send-disabled="sendDisabled"
            :agent-id="agentId"
            :assistant-mode="assistantMode"
            @status-change="emit('status-change', $event)"
            :cooperation-members="cooperationSessions"
            @thread-change="emit('thread-change', $event)"
            @open-session="navigateToSession"
            @open-main-trace="openMainTrace"
            @open-refs="openTurnSourcesPanel"
            @open-preview="openPanelPreview"
            @open-tree="openCooperationTree"
            @artifact-saved="handleArtifactSaved"
            @terminal="handleTerminal"
          >
            <template v-if="effectiveAssistantMode" #assistant-empty>
              <slot name="assistant-empty" />
            </template>
            <template #before-input>
              <CooperationAttention
                :key="currentChatId"
                :actions="cooperationPendingActions"
                :error="cooperationError"
                @open="openCooperationAttention"
                @refresh="refreshCooperation"
              />
            </template>
            <template #context-usage>
              <ContextUsageRing
                v-if="showStateEntry"
                ref="contextUsageRingRef"
                :panel-id="statePanelId"
                :expanded="detailsOpen"
                :used-tokens="contextUsageSummary.usedTokens"
                :limit-tokens="contextUsageSummary.limitTokens"
                :ratio="contextUsageSummary.ratio"
                @click="openUsagePanel"
              />
            </template>
            <template #input-actions-left="scope">
              <slot name="input-actions-left" v-bind="scope" />
            </template>
            <template #input-actions-right="scope">
              <slot name="input-actions-right" v-bind="scope" />
            </template>
          </SessionThreadView>
        </Teleport>
      </div>

      <div
        :id="statePanelId"
        role="region"
        :aria-label="optionsOpen ? entryTitle : statePanelTitle"
        tabindex="-1"
        ref="statePanelRef"
        :inert="!statePanelOpen"
        :aria-hidden="!statePanelOpen"
        class="side-panel side-panel--state"
        :class="{
          'is-visible': statePanelOpen,
          'is-embedded': statePanelPlacement.mode === 'embedded'
        }"
        :style="statePanelPlacement.style"
      >
        <slot v-if="optionsOpen" name="assistant-options" />
        <div
          v-else-if="!hasOptions || detailsOpen"
          class="state-panel"
          :style="{
            maxHeight: statePanelPlacement.style.maxHeight
          }"
        >
          <div class="side-panel__header state-panel-header">
            <span class="state-panel-title">{{ statePanelTitle }}</span>
            <button
              type="button"
              class="state-refresh-btn"
              title="刷新状态"
              aria-label="刷新状态"
              :disabled="isRefreshingState"
              @click.stop="refreshStatePanel()"
            >
              <RefreshCw :size="14" :class="{ 'is-spinning': isRefreshingState }" />
            </button>
          </div>

          <div class="state-panel-body" :aria-busy="isRefreshingState">
            <section v-if="currentAgentState?.warnings?.length" class="state-warning" role="status">
              <span class="state-section-title">警告</span>
              <p
                v-for="warning in currentAgentState.warnings"
                :key="`${warning.code}:${warning.source}`"
              >
                {{ warning.message }}
              </p>
            </section>
            <ContextUsagePanel
              v-if="currentChatId || currentTokenUsage"
              ref="contextUsagePanelRef"
              :usage="currentTokenUsage"
              :model-metrics="modelMetrics"
              :metrics-error="modelMetricsError"
              :compressing="currentThreadState?.contextCompressing"
              :compression-disabled="mainThread?.compressionDisabled ?? true"
              @compress="mainThread?.compressContext()"
            />

            <section
              v-if="currentStateFiles.length"
              class="state-section"
              :class="{ 'is-collapsed': !isStateSectionExpanded('files') }"
            >
              <button
                type="button"
                class="state-section-header"
                :aria-expanded="isStateSectionExpanded('files')"
                aria-controls="state-section-files"
                @click="toggleStateSection('files')"
              >
                <span class="state-section-label">
                  <span class="state-section-title">附件/文件</span>
                  <ChevronDown
                    :size="15"
                    class="state-section-chevron"
                    :class="{ 'is-collapsed': !isStateSectionExpanded('files') }"
                  />
                </span>
                <span class="state-section-meta">{{ currentStateFiles.length }}</span>
              </button>
              <div
                class="state-collapse-panel"
                :class="{ 'is-expanded': isStateSectionExpanded('files') }"
              >
                <div class="state-collapse-inner">
                  <div id="state-section-files" class="state-section-content">
                    <div class="state-list">
                      <button
                        v-for="file in currentStateFiles"
                        :key="file.key"
                        type="button"
                        class="state-list-item state-list-item--button state-list-item--file"
                        :title="`打开 ${file.name}`"
                        @click="openPanelPreview(file)"
                      >
                        <FileTypeIcon
                          :name="file.name || file.path"
                          :size="15"
                          class="state-list-item-icon"
                        />
                        <div class="state-list-item-body">
                          <div class="state-list-item-title">{{ file.name }}</div>
                        </div>
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </section>

            <section
              v-if="currentArtifactFiles.length"
              class="state-section"
              :class="{ 'is-collapsed': !isStateSectionExpanded('artifacts') }"
            >
              <button
                type="button"
                class="state-section-header"
                :aria-expanded="isStateSectionExpanded('artifacts')"
                aria-controls="state-section-artifacts"
                @click="toggleStateSection('artifacts')"
              >
                <span class="state-section-label">
                  <span class="state-section-title">产物</span>
                  <ChevronDown
                    :size="15"
                    class="state-section-chevron"
                    :class="{ 'is-collapsed': !isStateSectionExpanded('artifacts') }"
                  />
                </span>
                <span class="state-section-meta">{{ currentArtifactFiles.length }}</span>
              </button>
              <div
                class="state-collapse-panel"
                :class="{ 'is-expanded': isStateSectionExpanded('artifacts') }"
              >
                <div class="state-collapse-inner">
                  <div id="state-section-artifacts" class="state-section-content">
                    <div class="state-list">
                      <button
                        v-for="file in currentArtifactFiles"
                        :key="file.path"
                        type="button"
                        class="state-list-item state-list-item--button state-list-item--artifact"
                        :title="`打开 ${file.name}`"
                        @click="openPanelPreview(file)"
                      >
                        <FileTypeIcon
                          :name="file.name || file.path"
                          :size="15"
                          class="state-list-item-icon"
                        />
                        <div class="state-list-item-body">
                          <div class="state-list-item-title">{{ file.name }}</div>
                        </div>
                      </button>
                    </div>
                  </div>
                </div>
              </div>
            </section>

            <CooperationTree
              v-if="cooperationSessions.length > 1 || cooperationError"
              compact
              :sessions="cooperationSessions"
              :current-id="currentChatId"
            :assistant-session-id="effectiveAssistantMode ? (currentChatId || '') : ''"
              :error="cooperationError"
              @open-tree="openCooperationTree"
              @refresh="refreshCooperation"
            />

            <div v-if="!hasVisibleStateSections" class="state-panel-empty" role="status">
              {{ isRefreshingState ? '正在读取状态…' : '暂无状态内容' }}
            </div>
          </div>
        </div>
      </div>

      <div
        id="agent-file-panel"
        class="side-panel side-panel--file"
        :inert="!isFilePanelOpen"
        :aria-hidden="!isFilePanelOpen"
        ref="panelWrapperRef"
        :class="{
          'is-visible': isFilePanelOpen,
          'no-transition': isResizing
        }"
      >
        <AgentPanel
          ref="agentPanelRef"
          :key="accountVersion"
          :thread-id="currentChatId"
          :active-run-id="currentThreadState?.activeRunId || null"
          :run-active="Boolean(currentThreadState?.activeRunId && currentThreadState?.isStreaming)"
          :visible="isFilePanelOpen && workspaceActive && pageVisible"
          :active-preview="activeAgentPanelPreview"
          :panel-width-percentage="panelWidthPercentage"
          :preview-cache="agentPanelPreviewCache"
          :maximized="isAgentPanelMaximized"
          :sections="visibleAgentPanelSections"
          :start-sections="startPanelSections"
          :active-section-key="agentPanelActiveSectionKey"
          :filesystem-visible="agentPanelFilesystemVisible"
          :filesystem-polling-active="agentPanelFilesystemPollingActive"
          :filesystem-refresh-versions="filesystemRefreshVersions"
          :show-close="!hasWorkspaceNavigation || !showFileEntry || isAgentPanelMaximized"
          :assistant-mode="effectiveAssistantMode"
          @close="closeFilePanel(true)"
          @refresh="handleAgentStateRefresh"
          @resize="handlePanelResize"
          @resize-by="resizePanelBy"
          @resizing="handleResizingChange"
          @open-preview="openPanelPreview"
          @close-preview-path="closePanelPreviewPath"
          @toggle-maximize="toggleAgentPanelMaximized"
          @activate-section="activateAgentPanelSection"
          @open-start="showStartPanel"
          @open-start-section="openStartSection"
          @close-section="closePanelTab"
        >
          <template v-if="$slots['assistant-start-actions']" #start-actions>
            <slot name="assistant-start-actions" :open-trace="openMainTrace" />
          </template>
          <template #window-actions>
            <button
              v-if="showStateEntry && isAgentPanelMaximized"
              class="agent-nav-btn agent-state-btn"
              ref="panelStateTriggerRef"
              type="button"
              :title="hasOptions ? entryTitle : '主对话状态'"
              :aria-label="hasOptions ? entryTitle : '主对话状态'"
              :aria-controls="statePanelId"
              :aria-expanded="entryOpen"
              @click="toggleStatePanel"
            >
              <component :is="hasOptions ? SlidersHorizontal : Gauge" :size="16" />
            </button>
          </template>
          <template #session-content>
            <div
              v-for="tab in assistantTabs" :key="tab.key"
              v-show="assistantPanelOpen && agentPanelActiveSectionKey === tab.key && workspaceActive"
              class="assistant-tab-content"
              role="region"
              :aria-label="tab.title"
            >
              <slot
                name="assistant-panel"
                :tab="tab.key"
                :maximized="isAgentPanelMaximized"
                :active="assistantPanelOpen && agentPanelActiveSectionKey === tab.key && workspaceActive && pageVisible"
                :sessions="assistantTaskSessions"
                :error="cooperationError"
                :refresh="refreshCooperation"
                :reference-task="mainThreadVisible ? mainThread?.referenceTask : null"
              />
            </div>
            <CooperationTree
              v-if="agentPanelSections.some((section) => section.key === 'cooperation')"
              v-show="agentPanelActiveSectionKey === 'cooperation'"
              :sessions="cooperationSessions"
              :current-id="currentChatId"
              :assistant-session-id="effectiveAssistantMode ? (currentChatId || '') : ''"
              :error="cooperationError"
              :continue-disabled="mainThread?.threadWorkdirUnavailable"
              @open="openCooperationSession"
              @refresh="refreshCooperation"
              @control-error="handleExecutionError"
            />
            <div
              :id="mainChatPanelId"
              v-show="isAgentPanelMaximized && agentPanelActiveSectionKey === 'main-session'"
              class="panel-main-chat"
            ></div>
            <div
              v-for="section in agentPanelSections.filter((item) => item.type === 'session')"
              :key="section.key"
              v-show="agentPanelActiveSectionKey === section.key"
              class="panel-session-chat"
            >
              <ThreadTimeline
                v-if="section.sessionId === routeTraceSessionId && routeTraceTurnId"
                :key="routeTraceTurnId"
                :thread-id="section.sessionId"
                :trace-turn-id="routeTraceTurnId"
                :active="workspaceActive && isFilePanelOpen && agentPanelActiveSectionKey === section.key"
                :page-visible="pageVisible"
                @open-session="navigateToSession"
                @open-refs="openTurnSourcesPanel($event, section.sessionId)"
                @open-preview="openPanelPreview($event, section.sessionId)"
                @artifact-saved="handleArtifactSaved(section.sessionId)"
              />
              <SessionThreadView
                v-else
                :ref="(view) => setCooperationWorkspaceRef(section.sessionId, view)"
                :active="
                  workspaceActive && isFilePanelOpen && agentPanelActiveSectionKey === section.key
                "
                :page-visible="pageVisible"
                :cooperation-members="cooperationSessions"
                :initial-thread-id="section.sessionId"
                :read-only="effectiveAssistantMode"
                @open-session="navigateToSession"
                @open-refs="openTurnSourcesPanel($event, section.sessionId)"
                @open-preview="openPanelPreview"
                @open-tree="openCooperationTree"
                @artifact-saved="handleArtifactSaved"
                @terminal="handleTerminal"
              />
            </div>
          </template>
        </AgentPanel>
      </div>
    </div>
  </div>
</template>

<script setup>
import {
  computed,
  getCurrentInstance,
  nextTick,
  onActivated,
  onDeactivated,
  onMounted,
  onUnmounted,
  reactive,
  ref,
  useSlots,
  watch
} from 'vue'
import { useRouter } from 'vue-router'
import { ChevronDown, Gauge, PanelRight, RefreshCw, SlidersHorizontal } from '@lucide/vue'
import { agentApi } from '@/apis'
import { sandboxApi } from '@/apis/sandbox_api'
import { useUserStore } from '@/modules/identity'
import { useInfoStore } from '@/modules/settings'
import { handleChatError } from '@/shared/lib/errorHandler'
import FileTypeIcon from '@/shared/ui/FileTypeIcon.vue'
import { createSessionLinkNavigator, sessionLinkLocation } from '../model/sessionLinks'
import {
  getCooperationPendingActions,
  getSessionAttentionLabel
} from '../model/cooperationAttention'
import { COOPERATION_ACTIONS } from '../model/cooperationToolView'
import { getToolCallId } from '../model/toolCallProjection'
import { resolveContextUsageSummary } from '../model/contextUsage'
import { useSessionRuntimeStore } from '../model/sessionRuntime'
import { useSessionCooperation } from '../model/useSessionCooperation'
import { normalizeArtifacts } from '../model/artifacts'
import { getStatePanelPlacement } from '../model/statePanelLayout'
import {
  ASSISTANT_SECTIONS,
  BROWSER_SECTION,
  COOPERATION_SECTION,
  FILE_TREE_SECTION,
  MESSAGE_DEBUG_SECTION,
  START_SECTION,
  WORKSPACE_TREE_SECTION,
  TURN_SOURCES_SECTION,
  shouldPollAgentPanelFilesystem
} from '../model/agentPanelSections'
import { useSessionPanel } from '../model/useSessionPanel'
import AgentPanel from './workspace/AgentPanel.vue'
import ContextUsagePanel from './ContextUsagePanel.vue'
import ContextUsageRing from './ContextUsageRing.vue'
import CooperationAttention from './CooperationAttention.vue'
import CooperationTree from './CooperationTree.vue'
import SessionThreadView from './SessionThreadView.vue'
import SessionWorkspaceHeader from './SessionWorkspaceHeader.vue'
import ThreadTimeline from './ThreadTimeline.vue'

const props = defineProps({
  visible: { type: Boolean, default: true },
  agentId: { type: String, default: '' },
  initialProjectId: { type: String, default: '' },
  isNewSession: { type: Boolean, required: true },
  sendDisabled: { type: Boolean, default: false },
  assistantMode: { type: Boolean, default: false },
  assistantName: { type: String, default: '' },
  inlineSessionNavigation: { type: Boolean, default: false }
})
const emit = defineEmits(['thread-change', 'status-change'])
const router = useRouter()
const userStore = useUserStore()
const infoStore = useInfoStore()
const sessionRuntime = useSessionRuntimeStore()
const mainThread = ref(null)
const effectiveAssistantMode = computed(() => props.assistantMode || mainThread.value?.assistantMode === true)
const handleExecutionError = (threadId, error) => mainThread.value?.handleExecutionError(threadId, error)
const currentChatId = computed(() => mainThread.value?.threadId || null)
const currentThreadState = computed(() => sessionRuntime.peekThreadState(currentChatId.value))
const currentThread = computed(() => currentThreadState.value?.detail || null)
const chatMainRef = computed(() => mainThread.value?.timelineElement || null)
const messageInputDockRef = computed(() => mainThread.value?.inputDock || null)
const messageDebugEnabled = computed(() => infoStore.debugMode && userStore.isSuperAdmin)
const mainChatPanelId = `main-chat-panel-${getCurrentInstance().uid}`
const workspaceActivated = ref(true)
const workspaceActive = computed(
  () => workspaceActivated.value && props.visible && userStore.isLoggedIn
)
const slots = useSlots()
const hasWorkspaceNavigation = Boolean(slots['workspace-navigation'])
const pageVisible = ref(typeof document === 'undefined' || document.visibilityState === 'visible')
const cooperationWorkspaceRefs = new Map()
const isRefreshingState = ref(false)
const filePanelTriggerRef = ref(null)

const collapsedStateSections = reactive({
  files: false,
  artifacts: false
})
const localUIState = reactive({
  chatContentWidth: typeof window !== 'undefined' ? window.innerWidth : 0
})

const statePanelId = `agent-state-panel-${getCurrentInstance().uid}`
const statePanelOpen = ref(false)
const hasOptions = Boolean(slots['assistant-options'])
const statePanelTitle = '状态'
const entryTitle = computed(() => hasOptions ? '助理选项' : statePanelTitle)
const showingUsage = ref(false)
const optionsOpen = computed(() => hasOptions && statePanelOpen.value && !showingUsage.value)
const entryOpen = computed(() => hasOptions ? optionsOpen.value : statePanelOpen.value)
const detailsOpen = computed(() => statePanelOpen.value && !optionsOpen.value)
const contextUsageRingRef = ref(null)
const contextUsagePanelRef = ref(null)
const workspaceChatRef = ref(null)
const mainStateTriggerRef = ref(null)
const panelStateTriggerRef = ref(null)
const statePanelRef = ref(null)
const statePanelPlacement = ref({ mode: 'floating', style: {} })

const {
  accountVersion,
  isFilePanelOpen,
  isAgentPanelMaximized,
  isResizing,
  chatContentContainerRef,
  panelWrapperRef,
  filePanelWidthStyle,
  agentPanelPreviewCache,
  panelWidthPercentage,
  activeAgentPanelPreview,
  activeAgentPanelSection,
  agentPanelSections,
  agentPanelActiveSectionKey,
  showFilePanel,
  showStartPanel,
  openStartSection,
  filesystemRefreshVersions,
  markThreadFilesChanged,
  openPanelPreview,
  closePanelPreviewPath,
  toggleAgentPanelMaximized,
  handlePanelResize,
  handleResizingChange,
  showSection,
  activateAgentPanelSection,
  closeAgentPanelSection,
  hideFilePanel,
  resizePanelBy
} = useSessionPanel({
  defaultPanelRatio: props.assistantMode ? 0.35 : 0.5,
  threadId: currentChatId,
  statePanelOpen,
  containerWidth: computed(() => localUIState.chatContentWidth),
  showStart: computed(() => !effectiveAssistantMode.value)
})
const mainThreadVisible = computed(() =>
  workspaceActive.value && (!isAgentPanelMaximized.value || agentPanelActiveSectionKey.value === 'main-session')
)
const filePanelToggleLabel = computed(() => isFilePanelOpen.value ? '隐藏侧边栏' : '打开侧边栏')
let statePanelOpener = null

/** 浮层外点击收起；弹窗内的交互由弹窗自己处理。 */
function handleStatePointerdown(event) {
  if (!workspaceActive.value || !statePanelOpen.value || statePanelPlacement.value.mode !== 'floating') return
  if (event.target.closest?.(`.ant-modal-wrap, [aria-controls="${statePanelId}"]`)) return
  if (!event.composedPath().includes(statePanelRef.value)) closeStatePanel()
}

/** 关闭面板时允许键盘用户继续从原入口操作。 */
function closeStatePanel(restoreFocus = false) {
  statePanelOpen.value = false
  if (restoreFocus) (statePanelOpener?.isConnected ? statePanelOpener : stateTriggerRef.value)?.focus()
}

/** Escape 由最上层弹窗或当前工作区处理。 */
function handleStateKeydown(event) {
  if (event.key === 'Escape' && workspaceActive.value && statePanelOpen.value &&
      !event.defaultPrevented && !event.target.closest?.('.ant-modal-wrap')) {
    event.preventDefault()
    closeStatePanel(true)
  }
}

/** 状态面板靠右显示，保留顶部工具栏和输入区的操作空间。 */
const updateStatePanelPlacement = () => {
  if (!statePanelOpen.value || !stateTriggerRef.value || !workspaceChatRef.value) return
  const trigger = stateTriggerRef.value.getBoundingClientRect()
  if (!trigger.width || !trigger.height) return
  const workspace = workspaceChatRef.value.getBoundingClientRect()
  const input = messageInputDockRef.value?.getBoundingClientRect()
  const visibleInput = input?.height && input.top > trigger.bottom ? input : null
  // 按侧栏与工作区的边界量可用空间，状态栏预留的列宽不参与自身的布局判定。
  // 窄屏让状态浮层使用整个工作区，避免被叠加侧栏压缩。
  const overlaysSidebar = hasWorkspaceNavigation && workspace.width <= 768
  const filePanel = isFilePanelOpen.value && !isAgentPanelMaximized.value && !overlaysSidebar
    ? panelWrapperRef.value?.getBoundingClientRect()
    : null
  const right = Math.min(workspace.right, filePanel?.left ?? workspace.right)
  const mainArea = { left: workspace.left, right }
  const embeddedArea = !isAgentPanelMaximized.value && right - workspace.left >= 1000
    ? { left: right - 348, right: right - 8 }
    : null
  statePanelPlacement.value = getStatePanelPlacement(workspace, trigger, visibleInput, embeddedArea, mainArea)
}

const sideActive = computed(() => {
  if (isFilePanelOpen.value) return 'file'
  if (statePanelOpen.value) return 'state'
  return ''
})
const stateTriggerRef = computed(() =>
  isAgentPanelMaximized.value ? panelStateTriggerRef.value : mainStateTriggerRef.value
)
const currentAgentState = computed(() => currentThreadState.value?.agentState || null)
watch(currentAgentState, () => {
  const card = contextUsagePanelRef.value?.usageCard
  // 首次状态回读可能在用量卡片上方插入内容，保持当前键盘位置可见。
  if (statePanelOpen.value && card && card === document.activeElement) {
    card.scrollIntoView({ block: 'start' })
  }
}, { flush: 'post' })
const currentThreadAttachments = computed(() => mainThread.value?.attachments || [])
const isStreaming = computed(() => Boolean(currentThreadState.value?.isStreaming))
const currentTokenUsage = computed(() => {
  const usage = currentAgentState.value?.token_usage
  return usage && typeof usage === 'object' && !Array.isArray(usage) ? usage : null
})
const contextUsageSummary = computed(() => resolveContextUsageSummary(currentTokenUsage.value))
const currentArtifacts = computed(() => {
  const artifacts = currentAgentState.value?.artifacts
  return Array.isArray(artifacts) ? artifacts : []
})
const currentArtifactFiles = computed(() =>
  normalizeArtifacts(currentArtifacts.value).map((path) => ({
    path,
    name: path.split('/').pop() || path
  }))
)
const cooperationObservationEnabled = computed(
  () => workspaceActive.value && pageVisible.value && Boolean(currentThread.value)
)
const routeTraceSessionId = computed(() => {
  const { query, params } = router.currentRoute.value
  const target = props.inlineSessionNavigation
    ? query.session_id
    : params.thread_id === currentChatId.value && query.member_session_id
  return typeof target === 'string' ? target : ''
})
const routeTraceTurnId = computed(() => {
  const id = router.currentRoute.value.query.turn_id
  return routeTraceSessionId.value && typeof id === 'string' ? id : ''
})
const inboxTraceTurnId = computed(() => props.inlineSessionNavigation && routeTraceSessionId.value === currentChatId.value
  ? routeTraceTurnId.value : '')
const assistantTabs = computed(() => ASSISTANT_SECTIONS.filter(tab =>
  agentPanelSections.value.some(section => section.key === tab.key)
))
const assistantPanelOpen = computed(() => isFilePanelOpen.value && assistantTabs.value.some(tab => tab.key === agentPanelActiveSectionKey.value))
const showAssistantTaskHistory = computed(() => {
  if (!effectiveAssistantMode.value) return false
  if (assistantPanelOpen.value) return agentPanelActiveSectionKey.value === 'activity'
  if (!isFilePanelOpen.value) return false
  const section = activeAgentPanelSection.value
  if (section?.type === 'cooperation') return true
  if (section?.type !== 'session') return false
  // 委派轨迹还从目录读取所属会话的来源标题与成员身份。
  if (section.sessionId !== currentChatId.value) return true
  if (inboxTraceTurnId.value) return false
  // 主会话的完整轨迹仅在协作工具卡片需要解析历史任务时读取目录。
  const messages = sessionRuntime.threadMessages[section.sessionId] || []
  return messages.some(message => message.tool_calls?.some(call => getToolCallId(call) in COOPERATION_ACTIONS))
})
/** 空闲主界面观察新交付和人工待办；打开资料或协作详情时读取完整目录。 */
async function loadCooperationSummary(id) {
  if (!effectiveAssistantMode.value) return agentApi.getCooperationSummary(id)
  const [main, delegated] = await Promise.all([
    agentApi.getCooperationSummary(id), agentApi.getAssistantSessions({ activeOnly: !showAssistantTaskHistory.value })
  ])
  return { ...delegated, sessions: [...main.sessions, ...delegated.sessions] }
}

const {
  sessions: observedSessions,
  error: cooperationError,
  refresh: refreshCooperation
} = useSessionCooperation({
  threadId: computed(() => (userStore.isLoggedIn ? currentChatId.value : '')),
  enabled: cooperationObservationEnabled,
  watchSources: [effectiveAssistantMode, showAssistantTaskHistory],
  onSnapshot: sessionRuntime.reconcileCooperationSessions,
  loadSummary: loadCooperationSummary
})
// 普通会话链接也能打开登记主会话。专用页保存后直接使用新资料，普通入口读取协作摘要的当前名称。
const currentAssistantName = computed(() => props.assistantName || (effectiveAssistantMode.value
  ? observedSessions.value.find(session => session.session_id === currentChatId.value)?.name
  : ''))
const currentSessionTitle = computed(() => effectiveAssistantMode.value ? currentAssistantName.value : currentThread.value?.yuxi.title)
const cooperationSessions = computed(() => {
  const name = currentAssistantName.value
  if (!name || !currentChatId.value) return observedSessions.value
  return observedSessions.value.map(session => session.session_id === currentChatId.value
    ? { ...session, name, title: name }
    : session)
})
const assistantTaskSessions = computed(() => cooperationSessions.value.filter(
  (session) => session.session_id !== currentChatId.value && session.parent_session_id == null
))

const agentPanelRef = ref(null)

// 只在侧栏开始页查询可用操作。读取环境不创建或唤醒 VM。
const browserViewerAvailable = ref(false)
watch(
  () => workspaceActive.value && isFilePanelOpen.value && activeAgentPanelSection.value?.type === 'start',
  async (visible, _, onCleanup) => {
    browserViewerAvailable.value = false
    if (!visible) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    try {
      const environment = await sandboxApi.get({ signal: controller.signal })
      if (!controller.signal.aborted) {
        browserViewerAvailable.value = environment.actions?.browser_viewer?.enabled === true
      }
    } catch (error) {
      if (!controller.signal.aborted) console.warn('读取沙盒浏览器能力失败', error)
    }
  }
)

const startPanelSections = computed(() => [
  ...(slots['assistant-panel'] ? ASSISTANT_SECTIONS : []),
  FILE_TREE_SECTION,
  WORKSPACE_TREE_SECTION,
  ...(browserViewerAvailable.value ? [BROWSER_SECTION] : []),
  ...(cooperationSessions.value.length > 1 ? [COOPERATION_SECTION] : []),
  ...(messageDebugEnabled.value ? [MESSAGE_DEBUG_SECTION] : [])
])

/** 消息内"来源"改为在右侧栏展开；再次点击同一 Turn 的入口时收起面板。 */
const openTurnSourcesPanel = (payload, threadId = currentChatId.value) => {
  const turnId = payload?.turnId || ''
  const key = `sources:${threadId}`
  if (
    isFilePanelOpen.value &&
    agentPanelActiveSectionKey.value === key &&
    agentPanelSections.value.find((section) => section.key === key)?.turnId === turnId
  ) {
    closeFilePanel()
    return
  }
  const member = cooperationSessions.value.find((session) => session.session_id === threadId)
  showSection({
    ...TURN_SOURCES_SECTION,
    key,
    threadId,
    turnId,
    title: threadId === currentChatId.value
      ? TURN_SOURCES_SECTION.title
      : `${member?.title || member?.name || '协作成员'}的来源`,
    sources: {
      knowledgeChunks: Array.isArray(payload?.knowledgeChunks) ? payload.knowledgeChunks : [],
      webSources: Array.isArray(payload?.webSources) ? payload.webSources : []
    }
  })
}
const cooperationPendingActions = computed(() =>
  getCooperationPendingActions(cooperationSessions.value, currentChatId.value)
)
const visibleAgentPanelSections = computed(() => {
  const sessions = new Map(
    cooperationSessions.value.map((session) => [session.session_id, session])
  )
  const sections = agentPanelSections.value.map((section) => ({
    ...section,
    title: section.type === 'session' && section.sessionId === currentChatId.value && currentAssistantName.value
      ? (inboxTraceTurnId.value ? '事件处理轨迹' : currentAssistantName.value)
      : section.type === 'session' ? sessions.get(section.sessionId)?.title || section.title : section.title,
    attentionLabel:
      section.type === 'session' ? getSessionAttentionLabel(sessions.get(section.sessionId)) : ''
  }))
  return isAgentPanelMaximized.value
    ? [
        {
          key: 'main-session',
          type: 'main-session',
          title: '当前对话',
          avatarSeed: currentChatId.value
        },
        ...sections
      ]
    : sections
})

/** 保存成员视图引用，关闭标签时释放引用。 */
function setCooperationWorkspaceRef(sessionId, workspace) {
  if (workspace) cooperationWorkspaceRefs.set(sessionId, workspace)
  else cooperationWorkspaceRefs.delete(sessionId)
}

/** 待办入口复用标签，并在成员读取当前等待点后定位人工卡片。 */
async function openCooperationAttention(sessionId) {
  if (props.inlineSessionNavigation) await navigateToSession(sessionId)
  else openCooperationSession(sessionId)
  await nextTick()
  try {
    await cooperationWorkspaceRefs.get(sessionId)?.focusPendingAction()
  } catch (error) {
    handleChatError(error, 'load')
  } finally {
    void refreshCooperation()
  }
}

const openCooperationTree = () => showSection(COOPERATION_SECTION)

const sessionLinkNavigator = createSessionLinkNavigator({
  router,
  resolveTarget: (target) => agentApi.getSessionNavigation(target),
  isActive: () => workspaceActive.value,
  openTarget(destination, { restore }) {
    if (props.inlineSessionNavigation) {
      openCooperationSession(destination.session_id, destination.name)
      return
    }
    const exactTrace = Boolean(routeTraceTurnId.value && destination.session_id === routeTraceSessionId.value)
    if (
      restore &&
      (destination.tree_root_session_id !== currentChatId.value || (!destination.parent_session_id && !exactTrace))
    ) {
      throw new Error('会话不属于当前主页面')
    }
    if (destination.tree_root_session_id === currentChatId.value) {
      if (destination.parent_session_id || exactTrace)
        openCooperationSession(destination.session_id, destination.name)
      else if (isAgentPanelMaximized.value) agentPanelActiveSectionKey.value = 'main-session'
      else hideFilePanel()
    }
  },
  navigateRoute: (destination) => props.inlineSessionNavigation
    ? router.replace({ query: { ...router.currentRoute.value.query, session_id: destination.session_id, turn_id: undefined } })
    : router.push(sessionLinkLocation(destination)),
  onError: (error) => handleChatError(error, 'load')
})
watch(
  [workspaceActive, currentChatId, () => router.currentRoute.value],
  () => sessionLinkNavigator.invalidate(),
  { flush: 'sync' }
)
onUnmounted(() => sessionLinkNavigator.invalidate())

/** 嵌入会话把导航交给根工作区，避免侧栏递归嵌套。 */
async function navigateToSession(target) {
  const destination = props.inlineSessionNavigation && typeof target !== 'string' ? target.session_id : target
  await sessionLinkNavigator.navigate(destination)
}

/** 处理状态和开始页共用主会话轨迹，成功打开后聚焦对应标签。 */
async function openMainTrace() {
  const threadId = currentChatId.value
  if (!threadId) return
  if (props.inlineSessionNavigation) await navigateToSession(threadId)
  else openCooperationSession(threadId)
  if (!isFilePanelOpen.value || agentPanelActiveSectionKey.value !== `session:${threadId}`) return
  closeAgentPanelSection(START_SECTION.key)
  await agentPanelRef.value?.focusActiveTab()
}

/** 路由恢复先校验成员属于当前根页面，再打开侧栏。 */
async function openSessionFromRoute(sessionId) {
  if (!sessionId) {
    sessionLinkNavigator.invalidate()
    if (isAgentPanelMaximized.value) agentPanelActiveSectionKey.value = 'main-session'
    else if (activeAgentPanelSection.value?.type === 'session') {
      hideFilePanel()
    }
    return
  }
  if (props.inlineSessionNavigation && activeAgentPanelSection.value?.sessionId === sessionId && isFilePanelOpen.value) return
  await sessionLinkNavigator.navigate(sessionId, { restore: true })
}

const openCooperationSession = (sessionId, title) => {
  if (!props.inlineSessionNavigation && !effectiveAssistantMode.value && sessionId === currentChatId.value) {
    if (isAgentPanelMaximized.value) agentPanelActiveSectionKey.value = 'main-session'
    return
  }
  const session = cooperationSessions.value.find((item) => item.session_id === sessionId)
  const key = `session:${sessionId}`
  const fromInbox = assistantPanelOpen.value && document.activeElement?.closest('.assistant-tab-content')
  showSection({
    key,
    type: 'session',
    title: title || session?.title || session?.name || (sessionId === currentChatId.value ? currentAssistantName.value : '') || '会话轨迹',
    sessionId,
    avatarSeed: sessionId
  })
  if (fromInbox) void agentPanelRef.value?.focusActiveTab()
}

watch(messageDebugEnabled, (enabled) => {
  if (enabled) return
  const hadDebugSection = agentPanelSections.value.some(
    (section) => section.key === MESSAGE_DEBUG_SECTION.key
  )
  if (!hadDebugSection) return
  closeAgentPanelSection(MESSAGE_DEBUG_SECTION.key)
})

const isStateSectionExpanded = (key) => !collapsedStateSections[key]
const toggleStateSection = (key) => {
  collapsedStateSections[key] = !collapsedStateSections[key]
}
const currentStateFiles = computed(() => {
  const files = []
  const seenPaths = new Set()
  const pushFile = (entry, fallbackName = '文件') => {
    const path = String(entry?.path || entry?.file_path || entry?.file_name || entry?.name || '')
    if (!path || seenPaths.has(path)) return
    seenPaths.add(path)
    const name = entry?.file_name || entry?.name || path.split('/').pop() || fallbackName
    files.push({
      key: path,
      path,
      name
    })
  }

  currentThreadAttachments.value.forEach((attachment) => pushFile(attachment, '附件'))

  return files
})
const showStateEntry = computed(() => Boolean(currentThread.value))
const showFileEntry = showStateEntry
const hasVisibleStateSections = computed(
  () =>
    Boolean(currentAgentState.value?.warnings?.length) ||
    Boolean(currentChatId.value) ||
    Boolean(currentTokenUsage.value) ||
    currentStateFiles.value.length > 0 ||
    currentArtifactFiles.value.length > 0 ||
    cooperationSessions.value.length > 1
)

const modelMetrics = ref(null)
const modelMetricsError = ref(false)
const modelMetricsRefresh = ref(0)
watch(
  [workspaceActive, pageVisible, detailsOpen, currentChatId, modelMetricsRefresh],
  async ([active, visible, open, threadId], _, onCleanup) => {
    modelMetrics.value = null
    modelMetricsError.value = false
    if (!active || !visible || !open || !threadId) return
    const controller = new AbortController()
    onCleanup(() => controller.abort())
    try {
      const stats = await agentApi.getThreadModelMetrics(threadId, controller.signal)
      if (!controller.signal.aborted) modelMetrics.value = stats
    } catch {
      if (!controller.signal.aborted) modelMetricsError.value = true
    }
  },
  { immediate: true }
)

const shouldRefreshStateWhileStreaming = computed(
  () =>
    workspaceActive.value &&
    Boolean(currentChatId.value) &&
    isStreaming.value &&
    detailsOpen.value
)
const agentPanelFilesystemVisible = computed(
  () =>
    workspaceActive.value &&
    isFilePanelOpen.value &&
    (activeAgentPanelSection.value?.type === 'file-tree' ||
      (activeAgentPanelPreview.value?.workdir === true &&
        activeAgentPanelPreview.value.threadId === currentChatId.value))
)
const agentPanelFilesystemPollingActive = computed(() =>
  shouldPollAgentPanelFilesystem({
    panelOpen: isFilePanelOpen.value,
    pageVisible: workspaceActive.value && pageVisible.value,
    streaming: isStreaming.value,
    activeSection: activeAgentPanelSection.value,
    activePreview:
      activeAgentPanelPreview.value?.threadId === currentChatId.value
        ? activeAgentPanelPreview.value
        : null
  })
)
let streamingStateRefreshTimer = null
let chatMainResizeObserver = null
// 初始化延迟标志，避免首次挂载时 ResizeObserver 立即触发导致侧边栏意外关闭
let isResizeObserverReady = false
let resizeObserverReadyTimer = null

const armResizeObserver = (onReady) => {
  if (resizeObserverReadyTimer) {
    clearTimeout(resizeObserverReadyTimer)
  }

  isResizeObserverReady = false
  // keep-alive 切页回来时等布局稳定后再恢复宽度判断，避免隐藏态宽度污染侧边栏状态。
  resizeObserverReadyTimer = setTimeout(() => {
    isResizeObserverReady = true
    onReady?.()
  }, 50)
}

const stopChatMainResizeObserver = () => {
  if (resizeObserverReadyTimer) {
    clearTimeout(resizeObserverReadyTimer)
    resizeObserverReadyTimer = null
  }

  isResizeObserverReady = false

  if (chatMainResizeObserver) {
    chatMainResizeObserver.disconnect()
    chatMainResizeObserver = null
  }
}

const stopStreamingStateRefresh = () => {
  if (streamingStateRefreshTimer) {
    clearInterval(streamingStateRefreshTimer)
    streamingStateRefreshTimer = null
  }
}

const startStreamingStateRefresh = () => {
  stopStreamingStateRefresh()
  streamingStateRefreshTimer = setInterval(() => {
    if (!shouldRefreshStateWhileStreaming.value) return
    void handleAgentStateRefresh()
  }, 5000)
}

const startChatMainResizeObserver = () => {
  if (!chatMainRef.value || chatMainResizeObserver) {
    return
  }

  const syncLayoutMetrics = () => {
    localUIState.chatContentWidth =
      chatContentContainerRef.value?.clientWidth || window.innerWidth

    updateStatePanelPlacement()
  }

  syncLayoutMetrics()
  if (!window.ResizeObserver) return

  chatMainResizeObserver = new ResizeObserver((entries) => {
    // 初始化期间跳过检查，等待 layout 稳定
    if (!isResizeObserverReady) return

    if (!entries.length) return
    syncLayoutMetrics()
  })
  if (panelWrapperRef.value) chatMainResizeObserver.observe(panelWrapperRef.value)
  chatMainResizeObserver.observe(chatMainRef.value)
  if (chatContentContainerRef.value) {
    chatMainResizeObserver.observe(chatContentContainerRef.value)
  }
  if (messageInputDockRef.value) {
    chatMainResizeObserver.observe(messageInputDockRef.value)
  }
  armResizeObserver(() => {
    syncLayoutMetrics()
  })
}

onMounted(() => {
  if (typeof document !== 'undefined') {
    document.addEventListener('pointerdown', handleStatePointerdown, true)
    document.addEventListener('keydown', handleStateKeydown)
    document.addEventListener('visibilitychange', handlePageVisibilityChange)
  }

  nextTick(() => {
    startChatMainResizeObserver()
  })
})

onActivated(() => {
  workspaceActivated.value = true
  nextTick(() => {
    startChatMainResizeObserver()
  })
})

onDeactivated(() => {
  workspaceActivated.value = false
  stopChatMainResizeObserver()
  stopStreamingStateRefresh()
})

onUnmounted(() => {
  if (typeof document !== 'undefined') {
    document.removeEventListener('pointerdown', handleStatePointerdown, true)
    document.removeEventListener('keydown', handleStateKeydown)
    document.removeEventListener('visibilitychange', handlePageVisibilityChange)
  }
  stopChatMainResizeObserver()
  stopStreamingStateRefresh()
})

const handlePageVisibilityChange = () => {
  pageVisible.value = typeof document === 'undefined' || document.visibilityState === 'visible'
}

/** 根状态面板仅刷新自己显示的 Thread。 */
async function handleAgentStateRefresh() {
  const threadId = currentChatId.value
  if (!threadId || isRefreshingState.value) return
  isRefreshingState.value = true
  try {
    await Promise.all([
      sessionRuntime.fetchAgentState(threadId),
      mainThread.value?.refreshAttachments(threadId)
    ])
  } finally {
    isRefreshingState.value = false
  }
}

function refreshStatePanel() {
  modelMetricsRefresh.value++
  return handleAgentStateRefresh()
}

function handleTerminal(threadId) {
  markThreadFilesChanged(threadId)
  if (workspaceActive.value && pageVisible.value && threadId === currentChatId.value) {
    if (detailsOpen.value) modelMetricsRefresh.value++
    void sessionRuntime.fetchAgentState(threadId)
  }
}

function handleArtifactSaved(threadId) {
  markThreadFilesChanged(threadId)
  showSection(WORKSPACE_TREE_SECTION)
}

const toggleStatePanel = async (event, showUsage = false) => {
  if (entryOpen.value && !showUsage) return closeStatePanel()
  showingUsage.value = showUsage
  statePanelOpener = event.currentTarget
  statePanelOpen.value = true
  updateStatePanelPlacement()
  await nextTick()
  const panel = statePanelRef.value
  panel?.focus({ preventScroll: true })
  if (optionsOpen.value) return
  const body = panel?.querySelector('.state-panel-body')
  if (showUsage) {
    const usage = body?.querySelector('.token-usage-section')
    usage?.scrollIntoView({ block: 'start' })
  } else if (body) {
    body.scrollTop = 0
  }
  if (currentChatId.value && !currentAgentState.value) {
    await handleAgentStateRefresh()
  }
}

async function openUsagePanel(event) {
  if (!detailsOpen.value) void toggleStatePanel(event, true)
  else statePanelOpener = event.currentTarget
  await nextTick()
  const card = contextUsagePanelRef.value?.usageCard
  const target = card || statePanelRef.value
  target?.focus({ preventScroll: true })
  card?.scrollIntoView({ block: 'start' })
}

function closePanelTab(key) {
  closeAgentPanelSection(key)
  if (props.inlineSessionNavigation && !isFilePanelOpen.value) closeFilePanel()
}

function closeFilePanel(restoreFocus = false) {
  sessionLinkNavigator.invalidate()
  hideFilePanel()
  const { query } = router.currentRoute.value
  if (props.inlineSessionNavigation && query.session_id) {
    const remaining = { ...query }
    delete remaining.session_id
    delete remaining.turn_id
    void router.replace({ query: remaining })
  }
  if (restoreFocus) void nextTick(() => filePanelTriggerRef.value?.focus())
}

const toggleAgentPanel = () => {
  const nextOpen = !isFilePanelOpen.value

  if (!nextOpen) {
    closeFilePanel()
    return
  }

  if (agentPanelSections.value.length) showFilePanel()
  else showStartPanel()
}

watch(isAgentPanelMaximized, () => {
  void nextTick(updateStatePanelPlacement)
})
watch(
  [
    () => workspaceActive.value && currentThreadState.value?.readingReady ? currentChatId.value : null,
    () => currentThreadState.value?.pendingInterrupt?.waitpointId,
    () => currentThreadState.value?.pendingInterrupt?.waitpointId ? currentThreadState.value.runStateVersion : null
  ],
  ([threadId, waitpointId, runVersion], [previousThreadId, previousWaitpointId, previousRunVersion]) => {
    const waitingStateChanged = waitpointId && (waitpointId !== previousWaitpointId || runVersion !== previousRunVersion)
    if (threadId && (threadId !== previousThreadId || waitingStateChanged)) {
      void sessionRuntime.fetchAgentState(threadId)
    }
  }
)
watch(workspaceActive, (active) => {
  if (active) void nextTick(startChatMainResizeObserver)
  else stopChatMainResizeObserver()
})

defineExpose({
  assistantPanelOpen,
  /** 卡片与开始页共用标签，重复打开时切回已有内容。 */
  openAssistantPanel(key) {
    const section = [...ASSISTANT_SECTIONS, BROWSER_SECTION].find(tab => tab.key === key)
    if (!section) return
    openStartSection(section)
    void agentPanelRef.value?.focusActiveTab()
  },
  statePanelOpen,
  closeStatePanel,
  draftLoading: computed(() => mainThread.value?.draftLoading),
  appendDraftText(text) {
    if (isAgentPanelMaximized.value) toggleAgentPanelMaximized()
    if (localUIState.chatContentWidth <= 768) hideFilePanel()
    return mainThread.value?.appendDraftText(text)
  },
  selectThreadFromRoute: (threadId) => mainThread.value?.selectThreadFromRoute(threadId),
  openSessionFromRoute,
  navigateToSession
})

watch(
  shouldRefreshStateWhileStreaming,
  (shouldRefresh) => {
    if (shouldRefresh) {
      void handleAgentStateRefresh()
      startStreamingStateRefresh()
    } else {
      stopStreamingStateRefresh()
    }
  },
  { immediate: true }
)
</script>

<style lang="less" scoped>
.assistant-tab-content { display: flex; flex: 1; flex-direction: column; min-height: 0; overflow: hidden; }

.chat-container {
  display: flex;
  width: 100%;
  height: 100%;
  position: relative;
}

.chat {
  --header-height: var(--session-header-height, 40px);
  --docked-panel-width: var(--file-panel-width);

  position: relative;
  flex: 1;
  display: flex;
  flex-direction: column;
  overflow: hidden; /* Changed from overflow-x: hidden to overflow: hidden */
  position: relative;
  box-sizing: border-box;
  transition: all 0.3s ease;

  .chat-header {
    padding-inline-end: var(--session-header-padding-inline, 8px);
    transition: padding-inline-end .3s cubic-bezier(.4, 0, .2, 1);

    .agent-nav-btn:focus-visible {
      outline: 2px solid var(--main-color);
      outline-offset: -2px;
    }

    .session-title {
      font-size: 14px;
      line-height: 20px;
      font-weight: 400;
      color: var(--gray-900);
      max-width: 200px;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
      margin-left: 8px;
    }
  }

  &.has-file-panel .chat-header {
    padding-right: calc(var(--file-panel-width) + 8px);

    &.has-active-thread {
      border-bottom: 1px solid var(--gray-150);
    }
  }

  &:not(.has-file-panel, .has-workspace-navigation) .chat-header.has-active-thread {
    margin-bottom: calc(-1 * var(--header-height));
    background: linear-gradient(
      to bottom,
      var(--bg-page) 5%,
      color-mix(in srgb, var(--bg-page) 95%, transparent) 19%,
      color-mix(in srgb, var(--bg-page) 81%, transparent) 32%,
      color-mix(in srgb, var(--bg-page) 50%, transparent) 52.5%,
      color-mix(in srgb, var(--bg-page) 19%, transparent) 73%,
      color-mix(in srgb, var(--bg-page) 5%, transparent) 86%,
      transparent
    );
    pointer-events: none;

    :deep(.header__left),
    :deep(.header__right) {
      pointer-events: auto;
    }

    :deep(.header__left:not(:empty)),
    :deep(.header__right:not(:empty)) {
      background: var(--bg-page);
      border-radius: 8px;
      box-shadow: 0 0 8px 4px var(--bg-page);
    }

    + .chat-content-container {
      --chat-top-inset: var(--header-height);
    }
  }

  &.has-maximized-panel .chat-header {
    padding-right: 8px;
  }

  &.is-resizing-file-panel {
    .chat-header,
    .chat-main {
      transition: none;
    }
  }
}

.chat-content-container {
  flex: 1;
  display: flex;
  flex-direction: row;
  overflow: hidden;
  position: relative;
  width: 100%;
  contain: layout;
}

.chat-content-container.has-file-panel .chat-main {
  margin-right: var(--file-panel-width);
}

.assistant-mode .chat-content-container.has-file-panel {
  box-sizing: border-box;
  padding-right: var(--file-panel-width);

  .chat-main {
    margin-right: 0;
  }
}

.chat-content-container.has-embedded-state::after {
  content: '';
  flex: 0 0 364px;
}

.chat.has-maximized-panel .chat-main {
  margin-right: 0;
  min-width: 0;
}

.side-panel {
  flex: 0 0 auto;
  overflow: hidden;
  background: var(--gray-0);
  border: 1px solid var(--gray-150);
  border-radius: 10px;
  box-shadow:
    0 16px 40px var(--shadow-1),
    0 2px 10px var(--shadow-0);
  z-index: 20;
  min-width: 0;
  opacity: 0;
  pointer-events: none;
  transform: translateX(10px);
  will-change: width, flex-basis, opacity, transform;
  transition:
    width 0.24s cubic-bezier(0.16, 1, 0.3, 1),
    flex-basis 0.24s cubic-bezier(0.16, 1, 0.3, 1),
    opacity 0.22s ease,
    transform 0.24s cubic-bezier(0.16, 1, 0.3, 1);
}

.side-panel.is-visible {
  opacity: 1;
  pointer-events: auto;
  transform: translateX(0);
}

.side-panel.no-transition {
  transition: none !important;
}

.side-panel--file {
  position: absolute;
  top: 0;
  right: 0;
  bottom: 0;
  width: var(--docked-panel-width);
  z-index: 30;
  display: flex;
  height: auto;
  max-width: 100%;
  border: none;
  border-radius: 0;
  box-shadow: none;
}

.side-panel--state {
  position: absolute;
  top: calc(var(--header-height) + 8px);
  right: 8px;
  width: min(340px, calc(100% - 24px));
  min-width: 0;
  height: auto;
  margin: 0;
  z-index: 40;
  overflow: hidden;
  box-shadow:
    0 12px 28px var(--shadow-1),
    0 2px 8px var(--shadow-0);
}

.side-panel--state .state-panel {
  height: auto;
  max-height: calc(100vh - 16px);
}

.side-panel--state.is-embedded {
  box-shadow: none;
}

.state-panel {
  width: 100%;
  min-width: 0;
  height: 100%;
  display: flex;
  flex-direction: column;
  background: var(--gray-0);
  flex-shrink: 0;
  box-sizing: border-box;
}

.agent-segment-wrapper {
  width: fit-content;
  max-width: 100%;
  margin: 0 auto 18px;
  overflow-x: auto;
  scrollbar-width: none;

  &::-webkit-scrollbar {
    display: none;
  }

  :deep(.ant-segmented) {
    width: auto;
    max-width: 100%;
    white-space: nowrap;
    background: var(--gray-50);
    border: 1px solid var(--gray-150);
    border-radius: 10px;
  }

  :deep(.ant-segmented-group) {
    width: auto;
    display: inline-flex;
  }

  :deep(.ant-segmented-item) {
    flex: 0 0 auto;
    min-width: 0;
  }

  :deep(.ant-segmented-item-label) {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

.agent-switcher-wrapper {
  display: flex;
  justify-content: center;
  margin: 0 auto 18px;
}

.agent-switcher-btn {
  display: inline-flex;
  align-items: center;
  gap: 8px;
  min-width: 0;
  max-width: 100%;
  padding: 4px 12px;
  border: 1px solid var(--gray-150);
  border-radius: 8px;
  background: var(--gray-0);
  color: var(--gray-900);
  cursor: pointer;
  transition:
    background-color 0.2s ease,
    border-color 0.2s ease,
    color 0.2s ease;

  &:hover {
    background: var(--gray-0);
    border-color: var(--gray-200);
  }
}

.agent-switcher-icon,
.agent-switcher-chevron {
  flex-shrink: 0;
  color: var(--gray-600);
}

.agent-switcher-text {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

:deep(.agent-switcher-menu) {
  min-width: 220px;
}

:deep(.agent-switcher-menu-item) {
  display: flex;
  align-items: center;
  gap: 8px;
}

:deep(.agent-switcher-menu-icon) {
  flex-shrink: 0;
  color: var(--gray-600);
}

:deep(.agent-switcher-menu-text) {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

:deep(.agent-switcher-menu-badge) {
  flex-shrink: 0;
  padding: 1px 8px;
  border-radius: 999px;
  background: var(--main-30);
  color: var(--main-700);
  font-size: 12px;
}

@media (max-width: 1024px) {
  .chat-content-container.has-file-panel .chat-main {
    min-width: 350px;
  }

  .side-panel--file.is-visible {
    max-width: 100%;
  }
}

@media (max-width: 768px) {
  .chat.has-file-panel .chat-header {
    padding-right: 8px;
  }

  .chat-content-container.has-file-panel .chat-main {
    margin-right: 0;
    min-width: 0;
  }

  .assistant-mode .chat-content-container.has-file-panel {
    padding-right: 0;
  }

  .side-panel--file {
    top: calc(var(--header-height) + 4px);
  }

  .side-panel--file.is-visible {
    min-width: 0;
    max-width: calc(100% - 16px);
  }

  .side-panel--state.is-visible {
    min-width: 0;
    max-width: calc(100% - 24px);
  }

  .chat.has-maximized-panel .side-panel--file {
    top: 0;
    max-width: 100%;
  }

  .state-panel {
    width: 100%;
    min-width: 0;
  }

  .agent-segment-wrapper {
    margin-bottom: 8px;

    :deep(.ant-segmented-item-label) {
      font-size: 12px;
    }
  }

  .agent-switcher-wrapper {
    margin-bottom: 8px;
  }

  .agent-switcher-btn {
    width: 100%;
    justify-content: center;
  }

  .chat-header {
    :deep(.header__left) {
      .text {
        display: none;
      }
    }
  }
}

.chat.has-workspace-navigation {
  .chat-header, .chat-before-content {
    width: calc(100% - var(--docked-panel-width));
    transition: width .24s cubic-bezier(.16, 1, .3, 1);
  }

  .chat-header {
    padding-inline-end: var(--session-header-padding-inline, 8px);
  }

  .chat-content-container {
    box-sizing: border-box;
    padding-inline-end: var(--docked-panel-width);
    transition: padding-inline-end .24s cubic-bezier(.16, 1, .3, 1);
  }

  .side-panel--file {
    top: 0;
    max-width: 100%;
    transform: none;
  }

  &.is-resizing-file-panel {
    .chat-header, .chat-before-content, .chat-content-container { transition: none; }
  }
}

@media (prefers-reduced-motion: reduce) {
  .chat,
  .chat > .side-panel,
  .chat > .chat-header,
  .chat.has-workspace-navigation > :is(.chat-header, .chat-before-content, .chat-content-container) {
    transition: none;
  }
}

@media (max-width: 768px) {
  .chat.has-workspace-navigation:not(.has-maximized-panel) {
    --docked-panel-width: min(var(--file-panel-width), max(0px, calc(100% - 128px)));
  }
}

@container (max-width: 240px) {
  .workspace-header .hide-text { display: none; }
}

@container (max-width: 160px) {
  .workspace-header :deep(.header__right) { gap: 4px; }
  .workspace-header .agent-nav-btn { padding-inline: 4px; }
}

// 智能体选择器的图标对齐
.agent-segment-wrapper {
  :deep(.ant-segmented-item-label) {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  :deep(.agent-option-label) {
    display: flex;
    align-items: center;
    gap: 6px;
  }

  :deep(.agent-option-icon) {
    flex-shrink: 0;
    color: var(--gray-600);
  }
}
</style>

<style lang="less">
.agent-nav-btn {
  display: flex;
  gap: 6px;
  padding: 4px 8px;
  height: 28px;
  justify-content: center;
  align-items: center;
  border-radius: 6px;
  color: var(--gray-900);
  cursor: pointer;
  width: auto;
  font-size: 14px;
  line-height: 20px;
  border: none;
  background: transparent;

  @media (prefers-reduced-motion: no-preference) {
    transition: background-color .16s ease;
  }

  &:hover:not(.is-disabled) {
    background-color: var(--gray-100);
  }

  &:active:not(.is-disabled) {
    background-color: var(--gray-150);
  }

  &.is-disabled {
    cursor: not-allowed;
    opacity: 0.7;
    pointer-events: none;
  }

  .nav-btn-icon {
    width: 16px;
    height: 16px;
  }

  .loading-icon {
    animation: spin 1s linear infinite;
  }
}

.side-panel__header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  min-height: var(--header-height);
  padding: 4px 12px;
  background: var(--gray-25);
  border-bottom: 1px solid var(--gray-100);
  flex-shrink: 0;
}

.state-entry-btn.active {
  color: var(--main-700);
  background-color: var(--main-20);
}

.state-panel-header {
  padding: 10px 14px;
  padding-bottom: 0px;
  background: transparent;
  border-bottom: none;
}

.state-refresh-btn {
  display: inline-flex;
  align-items: center;
  justify-content: center;
  width: 24px;
  height: 24px;
  padding: 0;
  border: none;
  border-radius: 6px;
  color: var(--gray-500);
  background: transparent;
  cursor: pointer;
  opacity: 0;
  pointer-events: none;
  transition:
    opacity 0.16s ease,
    color 0.16s ease,
    background-color 0.16s ease;

  &:hover:not(:disabled) {
    color: var(--main-700);
    background: var(--gray-100);
  }

  &:disabled {
    cursor: not-allowed;
  }

  .is-spinning {
    animation: spin 1s linear infinite;
  }
}

.state-panel:hover .state-refresh-btn,
.state-panel:focus-within .state-refresh-btn,
.state-refresh-btn:focus-visible {
  opacity: 1;
  pointer-events: auto;
}

.state-refresh-btn:focus-visible { outline: 2px solid var(--main-color); outline-offset: -2px; }
@media (prefers-reduced-motion: reduce) {
  .state-refresh-btn, .agent-switcher-btn { transition: none; }
  .state-refresh-btn .is-spinning { animation: none; opacity: .6; }
}

@media (hover: none) {
  .state-refresh-btn {
    opacity: 1;
    pointer-events: auto;
  }
}

.state-panel-title {
  min-width: 0;
  font-size: 14px;
  font-weight: 400;
  color: var(--gray-500);
}

.state-section-meta {
  flex-shrink: 0;
  font-size: 12px;
  color: var(--gray-500);
}

.state-panel-body {
  flex: 1;
  min-height: 0;
  padding: 8px 14px 14px;
  display: flex;
  flex-direction: column;
  gap: 12px;
  overflow: auto;

  // 子项被 flex 压缩时会溢出贴底、吃掉 padding，空间不足应交给滚动
  > * {
    flex-shrink: 0;
  }
}

.state-warning {
  padding: 10px 12px;
  border-radius: 6px;
  background: var(--color-warning-50);
  color: var(--color-warning-900);

  p {
    margin: 4px 0 0;
    font-size: 13px;
    line-height: 1.6;
    white-space: pre-wrap;
    overflow-wrap: anywhere;
  }
}

.state-section {
  display: flex;
  flex-direction: column;

  .state-collapse-panel.is-expanded {
    margin-top: 6px;
  }
}

.state-collapse-panel {
  display: grid;
  grid-template-rows: 0fr;
  transition:
    grid-template-rows 0.24s cubic-bezier(0.16, 1, 0.3, 1),
    visibility 0.24s ease;
  visibility: hidden;
  min-width: 0;

  &.is-expanded {
    grid-template-rows: 1fr;
    visibility: visible;
  }
}

.state-collapse-inner {
  overflow: hidden;
  min-height: 0;
  opacity: 0;
  transform: translateY(-4px);
  transition:
    opacity 0.2s ease,
    transform 0.2s cubic-bezier(0.16, 1, 0.3, 1);
}

.state-collapse-panel.is-expanded .state-collapse-inner {
  opacity: 1;
  transform: translateY(0);
}

.state-section-header {
  width: 100%;
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  padding: 4px 0;
  border: none;
  border-radius: 6px;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;

  &:hover {
    .state-section-title,
    .state-section-chevron {
      color: var(--gray-900);
    }
  }

  &:focus-visible {
    outline: 2px solid var(--main-200);
    outline-offset: 2px;
  }
}

.state-section-label {
  min-width: 0;
  display: inline-flex;
  align-items: center;
  gap: 4px;
}

.state-section-title {
  font-size: 13px;
  font-weight: 600;
  color: var(--gray-800);
}

.state-section-chevron {
  flex-shrink: 0;
  color: var(--gray-400);
  transition:
    transform 0.22s cubic-bezier(0.16, 1, 0.3, 1),
    color 0.18s ease;

  &.is-collapsed {
    transform: rotate(-90deg);
  }
}

.state-section-content {
  min-width: 0;
}

.state-panel-empty {
  padding: 10px 12px;
  border-radius: 10px;
  background: var(--gray-25);
  color: var(--gray-500);
  font-size: 13px;
  text-align: center;
}

@media (prefers-reduced-motion: reduce) {
  .state-section-chevron,
  .state-collapse-panel,
  .state-collapse-inner {
    transition: none;
  }
}

.state-list {
  display: flex;
  flex-direction: column;
  gap: 8px;
}

.state-list-item {
  width: 100%;
  display: flex;
  align-items: center;
  gap: 7px;
  padding: 7px 9px;
  border: 1px solid var(--gray-100);
  border-radius: 10px;
  background: var(--gray-25);
  color: inherit;
  text-align: left;
}

.state-list-item--button {
  cursor: pointer;
}

.state-list-item--button:hover,
.state-list-item.is-clickable:hover {
  border-color: var(--main-200);
  background: var(--gray-0);
}

.state-list-item.is-clickable {
  cursor: pointer;
}

.state-list-item--file,
.state-list-item--artifact {
  min-height: 32px;
  padding: 5px 8px;
}

.state-list-item-icon {
  width: 15px;
  height: 15px;
  flex-shrink: 0;
  font-size: 15px;
}

.state-list-item-body {
  min-width: 0;
  flex: 1;
}

.state-list-item-title {
  font-size: 12px;
  font-weight: 600;
  color: var(--gray-900);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.state-list-item-meta {
  margin-top: 1px;
  font-size: 12px;
  line-height: 1.25;
  color: var(--gray-500);
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.hide-text {
  display: none;
}

@media (min-width: 769px) {
  .hide-text {
    display: inline;
  }
}

/* AgentState 按钮有内容时的样式 */
.agent-nav-btn.agent-state-btn.has-content:hover:not(.is-disabled) {
  color: var(--gray-900);
  background-color: var(--gray-100);
}

.agent-nav-btn.agent-state-btn.active {
  color: var(--gray-900);
  background-color: var(--gray-100);
}

.panel-main-chat,
.panel-session-chat {
  height: 100%;
  min-height: 0;
  display: flex;
  flex-direction: column;
}
.panel-session-chat .chat-main {
  margin-right: 0;
  min-height: 0;
}

.panel-session-chat .bottom {
  background: linear-gradient(to bottom, transparent, var(--gray-0) 10%);
}

.chat > .side-panel--state.is-floating {
  position: absolute;
  z-index: 40;
}
</style>

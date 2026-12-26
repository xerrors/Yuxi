<template>
  <section class="assistant" @open-work-reference.prevent="openReference($event.detail)" :class="{ 'is-setup': !loading && !loadError && !assistant }">
    <SessionWorkspaceHeader v-if="!workboardView && (loading || loadError || !assistant)" class="workspace-header">
      <template #left><slot name="workspace-navigation" :compact="false" /></template>
    </SessionWorkspaceHeader>
    <div v-if="loading" class="assistant-message" role="status">正在加载Assistant…</div>
    <div v-else-if="loadError" class="assistant-message" role="alert">
      <p>{{ loadError }}</p>
      <a-button @click="loadAssistant">重试</a-button>
    </div>
    <div v-else-if="!assistant && !memoryRequired" class="assistant-setup">
      <form class="assistant-form" @submit.prevent="createAssistant">
        <div class="setup-heading">
          <AgentNavIcon :size="40" />
          <h2>创建你的助理</h2>
          <p>从一个名字开始，之后可以在助理设置里修改名称和交流偏好。</p>
        </div>
        <div class="form-field">
          <label for="assistant-name">助理名称</label>
          <a-input id="assistant-name" v-model:value="form.name" placeholder="给助理起个名字" :disabled="saving" size="large" />
        </div>
        <p v-if="formError" class="assistant-error" role="alert">{{ formError }}</p>
        <a-button type="primary" html-type="submit" size="large" :loading="saving">创建助理 <ArrowRight :size="16" aria-hidden="true" /></a-button>
      </form>
    </div>
    <template v-else-if="assistant">
      <AssistantWorkboard
        v-if="workboardView"
        maximized
        :inspecting="!!inspection"
        @inspect="inspect"
        v-model:task-scope="workboardTaskScope"
        v-model:task-search="workboardTaskSearch"
        @discuss="referenceInChat('task', $event)"
      />
      <SessionWorkspace
        v-show="!workboardView"
        ref="workspaceRef"
        class="assistant-workspace"
        :visible="conversationActive"
        assistant-mode
        inline-session-navigation
        :assistant-name="assistant.name"
        :agent-id="assistant.agent_id"
        :is-new-session="false"
        :send-disabled="!modelAvailable"
        @status-change="sessionStatus = $event"
      >
        <template #workspace-navigation="{ compact }">
          <slot name="workspace-navigation" :compact="compact" :status-label="statusLabel" :status-tone="statusTone" />
        </template>
        <template v-if="!modelAvailable" #before-content>
          <div class="assistant-model-notice" role="alert">
            <CircleAlert :size="15" aria-hidden="true" />
            <span>{{ modelError || '助理模型不可用，请联系管理员。' }}</span>
            <a-button size="small" :loading="recheckingModel" @click="recheckModel">重新检查</a-button>
          </div>
        </template>
        <template #assistant-start-actions="{ openTrace }">
          <button type="button" class="panel-start-action" @click="openTrace">
            <ListTree :size="18" aria-hidden="true" />
            <span>查看完整轨迹</span>
          </button>
        </template>
        <template #assistant-options>
          <div class="assistant-options">
            <div class="assistant-profile-header">
              <div class="assistant-heading">
                <span class="assistant-name" :title="assistant.name">{{ assistant.name }}</span>
                <span class="assistant-status">
                  <span class="status-dot" :data-tone="statusTone" aria-hidden="true"></span>{{ statusLabel }}
                </span>
              </div>
              <div class="profile-actions">
                <button v-if="assistant.can_manage" type="button" class="lucide-icon-btn" title="助理设置" aria-label="助理设置" @click="openEditor">
                  <Settings :size="17" aria-hidden="true" />
                </button>
              </div>
            </div>
            <button class="option-entry" type="button" @click="channelsOpen = true">
              <MessagesSquare :size="16" aria-hidden="true" />消息渠道<ChevronRight :size="15" aria-hidden="true" />
            </button>
            <button class="option-entry" type="button" @click="workspaceRef?.openAssistantPanel('activity')">
              <Activity :size="16" aria-hidden="true" />工作动态<ChevronRight :size="15" aria-hidden="true" />
            </button>
            <button class="option-entry" type="button" @click="openInbox()">
              <Mail :size="16" aria-hidden="true" />收件箱<ChevronRight :size="15" aria-hidden="true" />
            </button>
            <button class="option-entry" type="button" @click="workspaceRef?.openAssistantPanel('tasks')">
              <ListTodo :size="16" aria-hidden="true" />事项<ChevronRight :size="15" aria-hidden="true" />
            </button>
            <button class="option-entry" type="button" @click="workspaceRef?.openAssistantPanel('schedules')">
              <CalendarClock :size="16" aria-hidden="true" />计划任务<ChevronRight :size="15" aria-hidden="true" />
            </button>
            <AssistantScheduleRecommendations @select="insertScheduleRecommendation" />
            <AssistantDevices @browser="workspaceRef.openAssistantPanel('browser')" />
          </div>
        </template>
        <template #assistant-panel="{ tab, active, maximized, sessions, error, refresh, referenceTask }">
          <div class="assistant-panel">
            <div v-if="tab === 'activity'" class="assistant-profile">
              <AssistantTaskList
                :sessions="sessions" :error="error" :can-reference="!!referenceTask"
                @open="openTask" @refresh="refresh"
                @reference="session => referenceTask?.(session)"
              />
            </div>
            <AssistantActivity
              v-if="tab === 'activity'" :active="active && pageActive && !workboardView"
              @open="openRecord($event, false, 'activity')"
            />
            <AssistantInboxList
              v-if="tab === 'inbox'" :active="active && pageActive && !workboardView" :initial-id="selectedLetter"
              @select="selectedLetter = $event" @trace="openInboxTrace" @record="openRecord" @reference="referenceInChat('inbox', $event)"
            />
            <AssistantWorkboard
              v-if="tab === 'tasks'"
              :maximized="maximized"
              :inspecting="!!inspection"
              v-model:task-scope="workboardTaskScope"
              v-model:task-search="workboardTaskSearch"
              @inspect="inspect"
              @discuss="referenceInChat('task', $event)"
            />
            <AssistantScheduledTasks v-if="tab === 'schedules'" />
          </div>
        </template>
        <template #assistant-empty>
          <div class="empty-conversation">
            <h2>和 {{ assistant.name }} 开始对话</h2>
            <p>聊聊你的想法，或告诉它你需要什么帮助。</p>
          </div>
        </template>
      </SessionWorkspace>
      <a-drawer
        v-if="inspection?.kind === 'inbox' && pageActive" open placement="right" width="clamp(560px, 50vw, 900px)"
        :body-style="{ display: 'flex', flexDirection: 'column', padding: 0, overflow: 'hidden' }"
        :header-style="{ padding: '10px 16px', borderColor: 'var(--border-surface)' }"
        :z-index="1100" :closable="false" @close="backFromInspection"
      >
        <template #title>
          <div class="inspection-heading">
            <button ref="inspectionBack" type="button" class="inspection-back" @click="backFromInspection">
              <ArrowLeft :size="16" />返回
            </button>
            <span>助理收件箱</span>
            <button class="lucide-icon-btn" type="button" aria-label="关闭预览" @click="closeInspection"><X :size="16" /></button>
          </div>
        </template>
        <AssistantInboxList
          standalone active :initial-id="inspection.id"
          @trace="openInboxTrace" @record="openRecord" @reference="referenceInChat('inbox', $event)"
        />
      </a-drawer>
      <AssistantSource v-if="inspection?.kind === 'source' && pageActive" :path="inspection.path" @close="backFromInspection" />
      <AssistantChannels v-if="pageActive && channelsOpen" @close="channelsOpen = false" />
      <AgentEditorSurface
        v-if="pageActive && assistant.can_manage"
        :open="editing"
        title="助理设置"
        editing
        :width="720"
        :busy="saving"
        @cancel="editing = false"
      >
        <div class="assistant-edit">
          <div class="form-field">
            <label for="assistant-settings-name">助理名称</label>
            <a-input id="assistant-settings-name" v-model:value="form.name" :disabled="saving" required />
          </div>
          <div class="form-field">
            <label for="assistant-prompt">交流偏好</label>
            <a-textarea id="assistant-prompt" v-model:value="form.system_prompt" :auto-size="{ minRows: 3, maxRows: 7 }" :disabled="saving" placeholder="例如，先给我结论，再列出需要我决定的事。" />
          </div>
          <a-spin v-if="settingsLoading || settingsError || hasRuntimeConfig" :spinning="settingsLoading">
            <AgentRuntimeConfigForm
              v-if="editing && hasRuntimeConfig"
              v-model="runtimeConfig"
              :configurable-items="runtimeConfigItems"
              :readonly="saving || settingsLoading"
              :show-resource-management="false"
              @refresh="readRuntimeConfig"
            />
            <div v-if="settingsError" class="assistant-settings-error" role="alert">
              <p class="assistant-error">{{ settingsError }}</p>
              <a-button type="link" @click="readRuntimeConfig">重试</a-button>
            </div>
          </a-spin>
          <p v-if="formError" class="assistant-error" role="alert">{{ formError }}</p>
        </div>
        <template #footer>
          <a-button :disabled="saving" @click="editing = false">取消</a-button>
          <a-button type="primary" :loading="saving" :disabled="settingsLoading" @click="saveAssistant">保存</a-button>
        </template>
      </AgentEditorSurface>
    </template>
    <a-modal
      :open="memoryRequired && pageActive"
      title="使用助理需要启用 Memory"
      :confirm-loading="enablingMemory"
      :closable="false"
      :mask-closable="false"
      :keyboard="!enablingMemory"
      :cancel-button-props="{ disabled: enablingMemory }"
      ok-text="启用"
      cancel-text="返回"
      @ok="enableMemory"
      @cancel="router.replace({ name: 'AgentComp' })"
    >
      <p>请先启用设置中的 Memory，让助理能够读取你的记忆并按需查阅历史消息。</p>
      <p v-if="memoryError" class="assistant-error" role="alert">{{ memoryError }}</p>
    </a-modal>
  </section>
</template>

<script setup>
defineOptions({ name: 'AssistantWorkspace' })
import { computed, nextTick, onActivated, onDeactivated, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { Activity, ArrowLeft, ArrowRight, CalendarClock, ChevronRight, CircleAlert, ListTodo, ListTree, Mail, MessagesSquare, Settings, X } from '@lucide/vue'
import { useRoute, useRouter } from 'vue-router'
import { agentApi } from '@/apis/agent_api'
import { useConfigStore } from '@/modules/settings'
import { userConfigApi } from '@/apis/user_config_api'
import { message } from 'ant-design-vue'
import AgentNavIcon from '@/shared/ui/AgentNavIcon.vue'
import SessionWorkspace from '@/modules/session/ui/SessionWorkspace.vue'
import SessionWorkspaceHeader from '@/modules/session/ui/SessionWorkspaceHeader.vue'
import AssistantTaskList from '@/modules/session/ui/AssistantTaskList.vue'
import AssistantActivity from './AssistantActivity.vue'
import AssistantInboxList from './AssistantInboxList.vue'
import AssistantSource from './AssistantSource.vue'
import { formatWorkReference } from '@/modules/session'
import AssistantChannels from './AssistantChannels.vue'
import AssistantDevices from './AssistantDevices.vue'
import AssistantWorkboard from './AssistantWorkboard.vue'
import AssistantScheduledTasks from './AssistantScheduledTasks.vue'
import AssistantScheduleRecommendations from './AssistantScheduleRecommendations.vue'
import AgentEditorSurface from './AgentEditorSurface.vue'
import AgentRuntimeConfigForm from './AgentRuntimeConfigForm.vue'
import { normalizeAgentConfigurableItems } from '../model/agentConfigUtils'

const route = useRoute()
const pageActive = ref(true)
const router = useRouter()
const workboardView = computed(() => route.query.workboard === 'tasks')
const conversationActive = computed(() => pageActive.value && !workboardView.value)
const workboardTaskScope = ref('all')
const workboardTaskSearch = ref('')

const selectedLetter = ref('')
const inspectionStack = shallowRef([])
const inspectionBack = ref(null)
const pendingInspections = new Map()
// 从原件进入另一条记录后，后退先回到原信。避免把 DOM 节点放进浏览器 history。
watch(() => route.fullPath, path => {
  const position = router.options.history.state.position
  const previous = pendingInspections.get(position)
  if (previous?.origin === path && pageActive.value) {
    inspectionStack.value = previous.stack
    pendingInspections.delete(position)
  } else if (inspectionStack.value.length) {
    inspectionStack.value = []
  }
  for (const key of pendingInspections.keys()) {
    if (key >= position) pendingInspections.delete(key)
  }
})
const inspection = computed(() => inspectionStack.value.at(-1))

/** 侧栏标签负责阅读历史收件，工作台的原件在当前对象之上查看。 */
function openInbox(id = '') {
  selectedLetter.value = id
  workspaceRef.value?.openAssistantPanel('inbox')
}

function inspect(target, trigger = document.activeElement) {
  inspectionStack.value = [...inspectionStack.value, { ...target, trigger }]
  nextTick(() => inspectionBack.value?.focus({ preventScroll: true }))
}

function backFromInspection() {
  const trigger = inspection.value?.trigger
  inspectionStack.value = inspectionStack.value.slice(0, -1)
  nextTick(() => trigger?.focus({ preventScroll: true }))
}

function closeInspection() {
  const trigger = inspectionStack.value[0]?.trigger
  inspectionStack.value = []
  nextTick(() => trigger?.focus({ preventScroll: true }))
}

/** 点击引用时始终按类型与稳定编号读取当前对象。 */
function openReference(target) {
  if (target.kind === 'inbox') openInbox(target.id)
  else if (target.source) {
    inspect({ kind: 'source', path: `agents/assistant/tasks/${target.id}.md` })
  } else openRecord(target, true)
}

function openRecord(item, fromConversation = false, source = 'inbox') {
  const state = {
    workboardPeek: ['task', item.id, item.line].filter(Boolean).join(':'),
    workboardSource: workboardView.value ? 'linked' : fromConversation ? 'conversation' : source
  }
  if (inspection.value?.kind === 'inbox'
    && item.id === route.query.item && String(item.line || '') === (route.query.item_line || '')) {
    closeInspection()
    return
  }
  if (inspection.value?.kind === 'inbox') {
    pendingInspections.set(router.options.history.state.position, { origin: route.fullPath, stack: inspectionStack.value })
  }
  closeInspection()
  return router.push({
    query: {
      ...route.query, workboard: 'tasks', item: item.id,
      item_line: item.line, session_id: undefined, turn_id: undefined
    },
    state
  })
}

/** 只向本人草稿追加可删除的引用，不带入原信正文或发信指令。 */
async function referenceInChat(kind, item) {
  const reference = kind === 'inbox'
    ? { kind, id: item.inbox_id, title: `${item.sender.uid} · ${item.title}` }
    : { kind, id: item.id, title: item.title }
  const token = formatWorkReference(reference)
  if (!token) return
  if (inspection.value) closeInspection()
  const fromWorkboard = workboardView.value
  if (fromWorkboard) {
    const failure = await router.push({
      query: {
        ...route.query, workboard: undefined, item: undefined, item_line: undefined,
        session_id: undefined, turn_id: undefined
      }
    })
    if (failure) return
  }
  pendingDraft.value = { text: `${token} `, fromWorkboard }
}

/** 计划建议只进入草稿，不创建或修改服务端计划。 */
function insertScheduleRecommendation(text) {
  workspaceRef.value?.closeStatePanel()
  pendingDraft.value = { text }
}
const configStore = useConfigStore()
const channelsOpen = ref(false)
const assistant = ref(null)
const modelAvailable = ref(false)
const modelError = ref('')
const loadingPhase = ref('memory')
const loading = computed(() => Boolean(loadingPhase.value))
const loadError = ref('')
const memoryRequired = ref(false)
const enablingMemory = ref(false)
const memoryError = ref('')
const saving = ref(false)
const editing = ref(false)
const formError = ref('')
const workspaceRef = ref(null)
defineExpose({ identity: computed(() => assistant.value) })
// 路由导航与详情回跳共用切换逻辑，关闭浮层并保留对话草稿。
watch(workboardView, () => workspaceRef.value?.closeStatePanel())
const pendingMainThread = ref('')
const pendingDraft = shallowRef(null)

// 普通会话链接进入主对话时也能直接打开站内信。定位后清除一次性参数。
watch([conversationActive, pendingMainThread, () => route.query.inbox_id], ([active, pending, id]) => {
  if (!active || pending || !workspaceRef.value || typeof id !== 'string' || !id) return
  openInbox(id)
  void router.replace({ query: { ...route.query, inbox_id: undefined } })
}, { flush: 'post' })

// 等主会话和输入区就绪后再追加选中的内容。离开页面时丢弃尚未写入的请求。
watch(
  [pendingDraft, conversationActive, pendingMainThread, loadError, () => workspaceRef.value?.draftLoading],
  ([draft, active, pending, error, preparing]) => {
    if (!draft) return
    if (active && !error && (pending || preparing)) return
    pendingDraft.value = null
    if (!active || (!error && workspaceRef.value?.appendDraftText(draft.text))) return
    if (draft.fromWorkboard) router.back()
    message.info('对话暂不可编辑，请稍后再试。')
  },
  { flush: 'post' }
)

const sessionStatus = ref('正在加载对话')
const statusLabel = computed(() => !modelAvailable.value && sessionStatus.value === '对话已就绪' ? '暂不可发送' : sessionStatus.value)
const statusTone = computed(() => {
  if (statusLabel.value === '对话已就绪') return 'ready'
  if (['助理暂不可用', '暂不可发送'].includes(statusLabel.value)) return 'error'
  if (['等待你的回应', '后续工作已暂停'].includes(statusLabel.value)) return 'attention'
  return statusLabel.value === '正在加载对话' ? 'loading' : 'busy'
})
const form = reactive({ name: '', system_prompt: '' })
const originalProfile = ref(null)
const runtimeConfig = ref({})
const runtimeConfigItems = shallowRef(null)
const hasRuntimeConfig = computed(() => Object.keys(runtimeConfigItems.value || {}).length > 0)
// 模型跟随系统助理默认值；知识库固定为全部可访问库；压缩与执行上限使用 Schema 默认值。
const ASSISTANT_FIXED_CONFIG_KEYS = new Set([
  'model',
  'knowledges',
  'summary_threshold',
  'summary_keep_messages',
  'summary_prompt',
  'summary_tool_result_token_limit',
  'max_execution_steps',
  'model_retry_times'
])
const originalRuntimeConfig = shallowRef({})
const settingsRequest = shallowRef(null)
const settingsLoading = computed(() => settingsRequest.value !== null)
const settingsError = ref('')

/** 从服务端结果恢复唯一主会话和模型状态。 */
function applyResult(result) {
  if (loadingPhase.value === 'profile') loadingPhase.value = ''
  assistant.value = result.assistant
  modelAvailable.value = result.model_available === true
  modelError.value = result.model_error || ''
  pendingMainThread.value = assistant.value?.thread_id || ''
}

// 登记可以在切页后返回。主会话只在页面和工作区都就绪时定位，失效的读取不能覆盖下一次打开。
watch([conversationActive, pendingMainThread, workspaceRef], async ([active, threadId, workspace], _, onCleanup) => {
  if (!active || !threadId || !workspace) return
  let current = true
  onCleanup(() => { current = false })
  // 工作区的延迟 Teleport 会在本轮渲染末尾挂载主时间线。
  await nextTick()
  if (!current) return
  const opened = await workspace.selectThreadFromRoute(threadId)
  if (!current) return
  pendingMainThread.value = ''
  if (!opened) loadError.value = '对话加载失败，请重试。'
  else if (route.query.session_id) await openTraceFromRoute(route.query.session_id)
}, { flush: 'post' })

let availabilityRevision = 0

/** 首次进入或手动重试时，重新打开主会话。 */
function loadAssistant() {
  return readAvailability(false)
}

/** 返回页面时保留已打开的工作区和资料草稿。 */
function refreshAvailability() {
  if (loading.value || !pageActive.value) return
  return readAvailability(Boolean(assistant.value))
}

/** 按页面读取顺序确认 Memory，仅允许在途资料读取更新发起时的助理。 */
async function readAvailability(refresh) {
  const revision = ++availabilityRevision
  const systemConfig = configStore.config
  let profileAtRead
  const isCurrent = () => revision === availabilityRevision && (!refresh || systemConfig === configStore.config) &&
    (profileAtRead === undefined || profileAtRead === assistant.value)
  if (!refresh) {
    loadingPhase.value = 'memory'
    loadError.value = ''
  }
  try {
    const config = await userConfigApi.get()
    if (!isCurrent()) return
    memoryRequired.value = !config.enable_memory
    if (memoryRequired.value) return

    // 资料写回只使旧的助理查询失效；保活返回时独立读取的 Memory 仍须生效。
    if (!refresh) loadingPhase.value = 'profile'
    profileAtRead = assistant.value
    const result = await agentApi.getAssistant()
    if (!isCurrent()) return
    if (!refresh) return applyResult(result)
    if (result.assistant?.id === profileAtRead.id) assistant.value = result.assistant
    modelAvailable.value = result.model_available === true
    modelError.value = result.model_error || ''
  } catch (error) {
    if (!isCurrent()) return
    if (!refresh) {
      loadError.value = error.message || 'Assistant加载失败'
    } else if (error.status === 403 || error.status === 404) {
      assistant.value = null
      loadError.value = error.message || '助理资料已不可访问'
    } else {
      modelAvailable.value = false
      modelError.value = error.message || '助理状态读取失败，请重试。'
    }
  } finally {
    if (!refresh && revision === availabilityRevision) loadingPhase.value = ''
  }
}

/** 保存已有的用户 Memory 开关，成功后继续进入助理。 */
async function enableMemory() {
  enablingMemory.value = true
  memoryError.value = ''
  try {
    const config = await userConfigApi.update({ enable_memory: true })
    if (!config.enable_memory) throw new Error('Memory 未启用，请重试。')
    memoryRequired.value = false
    await loadAssistant()
  } catch (error) {
    memoryError.value = error.message || 'Memory 启用失败，请重试。'
  } finally {
    enablingMemory.value = false
  }
}

const recheckingModel = ref(false)

/** 在当前会话重新检查可用性，并保留用户的消息草稿。 */
async function recheckModel() {
  recheckingModel.value = true
  try {
    await refreshAvailability()
  } finally {
    recheckingModel.value = false
  }
}

onMounted(loadAssistant)
onActivated(() => {
  // KeepAlive 首次挂载也会触发激活，只有离开后再回来才重新读取。
  if (pageActive.value) return
  pageActive.value = true
  if (loading.value) void loadAssistant()
  else void refreshAvailability()
  if (assistant.value && workspaceRef.value && !loading.value && !pendingMainThread.value) void openTraceFromRoute(route.query.session_id)
})
onDeactivated(() => {
  pageActive.value = false
  availabilityRevision++
})
watch(() => configStore.config, refreshAvailability)
watch(() => assistant.value?.can_manage, (canManage) => {
  if (!canManage) editing.value = false
}, { flush: 'sync' })
// 关闭编辑器或重新加载表单时，忽略上一个草稿的配置读取结果。
watch([editing, loading], () => {
  settingsRequest.value = null
}, { flush: 'sync' })

/** 创建后以服务端返回的身份打开主会话。 */
async function createAssistant() {
  if (!form.name.trim()) {
    formError.value = '请输入助理名称。'
    return
  }
  saving.value = true
  formError.value = ''
  try {
    applyResult(await agentApi.createAssistant({ name: form.name.trim() }))
  } catch (error) {
    formError.value = error.message || '创建失败，请重试。'
  } finally {
    saving.value = false
  }
}

/** 从助理面板打开任务轨迹。 */
function openTask(sessionId, title) {
  workspaceRef.value?.navigateToSession(sessionId, title)
}

/** 收件事实指定所属轮次；链接可在刷新后恢复。 */
async function openInboxTrace(event) {
  const threadId = assistant.value.thread_id
  const alreadyOnThread = route.query.session_id === threadId
  closeInspection()
  const target = { query: { tab: 'assistant', session_id: threadId, turn_id: event.turn_id } }
  if (workboardView.value) await router.push(target)
  else await router.replace(target)
  if (alreadyOnThread) await openTraceFromRoute(threadId)
}

/** 复制当前资料到编辑草稿。 */
function openEditor() {
  originalProfile.value = {
    name: assistant.value.name,
    system_prompt: assistant.value.system_prompt || ''
  }
  Object.assign(form, originalProfile.value)
  formError.value = ''
  runtimeConfigItems.value = null
  runtimeConfig.value = {}
  originalRuntimeConfig.value = {}
  editing.value = true
  void readRuntimeConfig()
}

/** 首次装载配置草稿，刷新候选时保留正在编辑的选择。 */
async function readRuntimeConfig() {
  settingsError.value = ''
  const request = agentApi.getAssistantSettings()
  settingsRequest.value = request
  try {
    const { context, configurable_items: items } = await request
    if (settingsRequest.value !== request) return
    const runtimeItems = normalizeAgentConfigurableItems(items)
    delete runtimeItems.system_prompt
    for (const key of ASSISTANT_FIXED_CONFIG_KEYS) delete runtimeItems[key]
    if (!runtimeConfigItems.value) {
      originalRuntimeConfig.value = Object.fromEntries(
        Object.entries(context).filter(([key]) => Object.hasOwn(runtimeItems, key))
      )
      runtimeConfig.value = { ...originalRuntimeConfig.value }
    }
    runtimeConfigItems.value = runtimeItems
  } catch (error) {
    if (settingsRequest.value === request) settingsError.value = error.message || '助理运行配置读取失败'
  } finally {
    if (settingsRequest.value === request) settingsRequest.value = null
  }
}

/** 保存资料，以服务端结果确认生效。 */
async function saveAssistant() {
  if (!form.name.trim()) {
    formError.value = '请输入助理名称。'
    return
  }
  const original = originalProfile.value
  const updates = {}
  if (form.name.trim() !== original.name) updates.name = form.name.trim()
  const context = Object.fromEntries(Object.entries(runtimeConfig.value).filter(([key, value]) =>
    Object.hasOwn(runtimeConfigItems.value || {}, key) &&
    JSON.stringify(value) !== JSON.stringify(originalRuntimeConfig.value[key])
  ))
  if (form.system_prompt !== original.system_prompt) context.system_prompt = form.system_prompt
  if (Object.keys(context).length) updates.config_json = { context }
  if (!Object.keys(updates).length) {
    editing.value = false
    return
  }
  saving.value = true
  formError.value = ''
  try {
    const result = await agentApi.updateAssistant(updates)
    assistant.value = result.assistant
    modelAvailable.value = result.model_available === true
    modelError.value = result.model_error || ''
    editing.value = false
  } catch (error) {
    formError.value = error.message || '保存失败，请重试。'
    if (error.status === 403 && assistant.value) {
      assistant.value = { ...assistant.value, can_manage: false }
      message.error(formError.value)
    }
  } finally {
    saving.value = false
  }
}

/** 轨迹读取失败不遮蔽仍可使用的主对话。 */
async function openTraceFromRoute(sessionId) {
  // 保活页面的路由 watcher 先于子组件激活；等待工作区恢复后再校验导航有效性。
  await nextTick()
  try {
    if (!conversationActive.value || route.name !== 'AgentManageComp') return
    await workspaceRef.value?.openSessionFromRoute(typeof sessionId === 'string' ? sessionId : '')
  } catch (error) {
    message.error(error.message || '轨迹加载失败')
  }
}

watch(() => route.query.session_id, (sessionId) => {
  if (pageActive.value && route.name === 'AgentManageComp' && assistant.value && !loading.value) void openTraceFromRoute(sessionId)
})
</script>

<style scoped>
.assistant { display: flex; flex-direction: column; height: 100%; min-height: 0; color: var(--color-text); background: var(--bg-page); }
.assistant.is-setup { overflow-y: auto; }
.assistant-message { margin: auto; padding: 32px; text-align: center; }
.assistant-setup { flex: 0 0 auto; width: min(440px, calc(100% - 48px)); margin: auto; padding: 48px 0; }
.assistant-form, .assistant-edit, .form-field { display: flex; flex-direction: column; align-items: stretch; }
.assistant-form { gap: 24px; min-width: 0; }
.setup-heading { display: flex; flex-direction: column; align-items: center; text-align: center; padding-bottom: 8px; }
.setup-heading p { margin: 8px 0 0; color: var(--color-text-secondary); font-size: 13px; line-height: 1.6; }
.setup-heading h2 { margin: 16px 0 0; font-size: 22px; line-height: 1.35; }
.empty-conversation p { color: var(--color-text-secondary); line-height: 1.6; }
.form-field { gap: 8px; }
.form-field label { font-size: 13px; }
.assistant-panel { display: flex; flex-direction: column; flex: 1; min-height: 0; overflow: auto; scrollbar-width: thin; }
.assistant-profile { padding: 0 16px; }
.option-entry { display: flex; align-items: center; gap: 10px; width: calc(100% + 16px); min-height: 38px; padding: 8px; margin-inline: -8px; border: 0; border-radius: var(--radius-control); background: transparent; color: var(--color-text); font-size: 14px; cursor: pointer; transition: background-color .16s ease; }
.option-entry:hover { background: var(--gray-50); }
.option-entry:active { background: var(--gray-150); }
.option-entry:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
.option-entry svg:last-child { margin-left: auto; color: var(--color-text-tertiary); }
.assistant-options { padding: 16px; overflow: auto; max-height: inherit; scrollbar-width: thin; }
.assistant-panel > .mailbox { min-height: 260px; }
.inspection-heading, .inspection-back { display: flex; align-items: center; gap: 8px; }
.inspection-heading { color: var(--color-text); justify-content: space-between; font-size: 14px; }
.inspection-heading .lucide-icon-btn { display: grid; place-items: center; width: 32px; height: 32px; flex: none; padding: 0; color: var(--color-text-secondary); background: transparent; border: 0; border-radius: var(--radius-control); cursor: pointer; transition: background-color .16s ease, color .16s ease; }
.inspection-heading .lucide-icon-btn:hover { background: var(--gray-100); color: var(--color-text); }
.inspection-heading span { overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.inspection-back { background: transparent; border: 0; min-height: 32px; padding: 4px; border-radius: var(--radius-control); cursor: pointer; color: var(--color-text-secondary); font-size: 13px; flex-shrink: 0; transition: background-color .16s ease, color .16s ease; }
.inspection-back:hover { background: var(--gray-100); color: var(--color-text); }
.inspection-back:active, .inspection-heading .lucide-icon-btn:active { background: var(--gray-150); }
.inspection-back:focus-visible, .inspection-heading .lucide-icon-btn:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
.assistant-profile-header { margin-bottom: 12px; display: flex; align-items: center; gap: 12px; }
.assistant-heading { flex: 1; min-width: 0; display: grid; gap: 2px; font-size: 12px; color: var(--color-text-tertiary); }
.assistant-name { color: var(--color-text); font-size: 16px; line-height: 22px; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
.assistant-status { display: flex; align-items: center; gap: 6px; }
/* 状态圆点沿用导航的 statusTone 映射，未知状态保持中性灰。 */
.status-dot { flex: none; width: 8px; height: 8px; border-radius: 50%; background: var(--gray-400); }
.status-dot[data-tone="ready"] { background: var(--color-success-500); }
.status-dot[data-tone="attention"] { background: var(--color-warning-500); }
.status-dot[data-tone="error"] { background: var(--color-error-500); }
.status-dot[data-tone="busy"] { background: var(--main-color); }
.profile-actions { display: flex; gap: 4px; }
.profile-actions button { display: grid; place-items: center; width: 32px; height: 32px; padding: 0; color: var(--color-text-secondary); border: 0; border-radius: var(--radius-control); background: transparent; cursor: pointer; transition: background-color .16s ease, color .16s ease; }
.profile-actions button:hover, .profile-actions button[aria-expanded="true"] { background: var(--gray-50); color: var(--color-text); }
.profile-actions button:active { background: var(--gray-100); }
.profile-actions button:disabled { background: transparent; color: var(--gray-400); cursor: not-allowed; }
.assistant-model-notice { display: flex; flex-wrap: wrap; gap: 7px; align-items: center; width: min(720px, calc(100% - 48px)); margin: 12px auto 0; padding: 8px 12px; border-radius: var(--radius-control); background: var(--color-warning-50); color: var(--color-warning-900); font-size: 13px; line-height: 1.5; }
.assistant-model-notice svg { flex: 0 0 auto; }
.assistant-model-notice :deep(.ant-btn) { flex: none; }
.assistant-workspace { flex: 1; min-height: 0; }
.empty-conversation { display: flex; flex-direction: column; align-items: center; }
.empty-conversation h2 { margin: 0 0 6px; color: var(--color-text); font-size: 20px; line-height: 1.4; }
.empty-conversation p { margin: 0; font-size: 14px; }
.assistant-edit {
  --runtime-selection-bg: var(--gray-50);
  --runtime-selection-border: var(--gray-300);
  --runtime-selection-text: var(--color-text);
  --runtime-selection-accent: var(--main-700);
  gap: 20px;
  padding: 8px 24px 20px;
  max-height: calc(100dvh - 240px);
  overflow-y: auto;
}
.assistant-edit :deep(.options-grid) { grid-template-columns: repeat(auto-fit, minmax(184px, 1fr)); }
.assistant-edit :deep(.config-item.resource-config-item:not(:last-child)) { margin-bottom: 24px; }
.assistant-edit :deep(.config-field-heading) { margin-bottom: 2px; }
.assistant-edit :deep(.selection-toolbar) { margin-bottom: 6px; }
.assistant-edit :deep(.runtime-config-content) { padding: 0; min-width: 0; }
.assistant-settings-error { display: flex; align-items: center; justify-content: space-between; }
.profile-actions button:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
.assistant-error { color: var(--color-error-700); margin: 0; }
@media (max-height: 700px) {
  .assistant-setup { margin: 0 auto; padding: 32px 0; }
}
@media (prefers-reduced-motion: reduce) {
  .profile-actions button, .inspection-back, .inspection-heading .lucide-icon-btn { transition: none; }
}
</style>

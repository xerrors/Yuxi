<template>
  <div class="agent-view">
    <div v-if="navigationFailed" class="navigation-status" role="alert">
      对话读取失败，请重试。
      <a-button @click="retryNavigation++">重新读取对话</a-button>
    </div>
    <div v-else-if="assistantMode === null" class="navigation-status" role="status" aria-label="正在加载对话">
      <a-spin />
    </div>
    <SessionWorkspace
      v-else
      ref="workspaceRef"
      :assistant-mode="assistantMode"
      class="agent-session-workspace"
      :initial-project-id="draftProjectId"
      :is-new-session="!threadId"
      @thread-change="handleThreadChange"
    >
      <template #input-actions-left="{ hasActiveThread, isCreatingThread, agentId: sessionAgentId }">
        <SessionAgentPicker
          v-if="!assistantMode"
          :agent-id="sessionAgentId"
          :has-active-thread="hasActiveThread"
          :is-creating-thread="isCreatingThread"
          :start-new-session="startNewSession"
        />
      </template>
    </SessionWorkspace>
  </div>
</template>

<script setup>
import { computed, onActivated, onBeforeUnmount, onDeactivated, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import SessionWorkspace from '@/modules/session/ui/SessionWorkspace.vue'
import SessionAgentPicker from '@/modules/agents/ui/SessionAgentPicker.vue'
import { agentApi } from '@/apis'
import { useAgentStore } from '@/modules/agents'
import { useUserStore } from '@/modules/identity'
import { useChatThreadsStore } from '@/modules/session'
import { handleChatError } from '@/shared/lib/errorHandler'
import { createThreadRouteCoordinator } from './agent/threadRouteCoordinator'

const props = defineProps({
  memberSessionId: { type: String, default: '' },
  threadId: { type: String, default: '' },
  agentId: { type: String, default: '' },
  projectId: { type: String, default: '' }
})
const emit = defineEmits(['session-created'])
const router = useRouter()
const agentStore = useAgentStore()
const workspaceRef = ref(null)
const active = ref(true)
const draftProjectId = computed(() => (props.threadId ? '' : props.projectId))
const ownsCurrentRoute = computed(() => {
  const route = router.currentRoute.value
  return (
    active.value &&
    ['AgentComp', 'AgentCompWithThreadId'].includes(route.name) &&
    (route.params.thread_id || '') === props.threadId
  )
})

const userStore = useUserStore()
const chatThreadsStore = useChatThreadsStore()
const assistantMode = ref(null)
const navigationFailed = ref(false)
const retryNavigation = ref(0)

// 普通列表已排除助理主会话。其他直达链接在挂载阅读器前核对本人登记，避免先加载完整轨迹。
watch([() => props.threadId, () => userStore.token, retryNavigation], async ([threadId, token], _, onCleanup) => {
  navigationFailed.value = false
  if (!threadId || chatThreadsStore.threads.some(thread => thread.id === threadId)) {
    assistantMode.value = false
    return
  }
  assistantMode.value = null
  if (!token) return
  let current = true
  onCleanup(() => { current = false })
  try {
    const target = await agentApi.getSessionNavigation(threadId)
    if (!current) return
    if (target.session_id !== threadId || typeof target.is_assistant_main !== 'boolean') {
      throw new Error('无法确认会话身份')
    }
    assistantMode.value = target.is_assistant_main
  } catch (error) {
    if (!current) return
    navigationFailed.value = true
    if (ownsCurrentRoute.value && [403, 404, 410].includes(error?.status)) {
      return router.replace({ name: 'AgentComp' })
    }
  }
}, { immediate: true })

const coordinator = createThreadRouteCoordinator({
  initializeAgents: async () => {
    if (!agentStore.isInitialized) await agentStore.initialize()
  },
  selectAgent: (id) => agentStore.selectAgent(id),
  rejectThread: () => router.replace({ name: 'AgentComp' }),
  consumeAgent: () => {
    const query = { ...router.currentRoute.value.query }
    delete query.agent_id
    return router.replace({ name: 'AgentComp', query })
  },
  onError: (error) => handleChatError(error, 'load')
})

watch(
  [workspaceRef, () => props.threadId, () => props.agentId, () => props.memberSessionId, ownsCurrentRoute],
  ([selection, threadId, agentId, memberSessionId, ownsRoute]) => {
    void coordinator.sync({ threadId, agentId, memberSessionId }, ownsRoute ? selection : null)
  },
  { immediate: true }
)
onActivated(() => {
  active.value = true
})
onDeactivated(() => {
  active.value = false
})
onBeforeUnmount(() => coordinator.dispose())

/** 智能体创建后的新会话准备由页面协调。 */
async function startNewSession() {
  if (!ownsCurrentRoute.value) return
  if (props.threadId) return router.push({ name: 'AgentComp' })
  return workspaceRef.value?.selectThreadFromRoute('')
}

/** 将工作区的新会话身份同步到路由。 */
function handleThreadChange(id) {
  if (!ownsCurrentRoute.value || coordinator.isSyncing()) return
  const nextThreadId = id || ''
  if (props.threadId === nextThreadId) return
  if (!props.threadId && nextThreadId) {
    emit('session-created', nextThreadId)
    return
  }
  const location = nextThreadId
    ? { name: 'AgentCompWithThreadId', params: { thread_id: nextThreadId } }
    : { name: 'AgentComp' }
  void router.replace(location)
}
</script>

<style scoped>
.agent-view {
  display: flex;
  position: relative;
  flex-direction: row;
  min-width: 0;
  width: 100%;
  height: 100vh;
  overflow: hidden;
}
.navigation-status {
  margin: auto;
  display: flex;
  align-items: center;
  gap: 12px;
}
.agent-session-workspace {
  flex: 1;
  min-width: 0;
  width: auto;
}
</style>

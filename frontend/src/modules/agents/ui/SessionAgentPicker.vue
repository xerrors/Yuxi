<template>
  <ActionDropdown
    upward
    v-if="selectedAgentId"
    v-model:open="agentDropdownOpen"
    v-model:search="agentSearchKeyword"
    search-placeholder="搜索智能体"
    :disabled="isCreatingThread"
  >
    <template #trigger>
      <ActionTrigger
        data-session-agent-picker
        :label="currentAgentLabel"
        :open="agentDropdownOpen"
        :disabled="isCreatingThread"
        :collapse-label="currentAgentOption?.isDefault"
      >
        <template #icon>
          <FallbackAvatar
            v-if="currentAgentOption"
            :src="currentAgentOption.icon"
            :name="currentAgentOption.label"
            :seed="currentAgentOption.value || currentAgentOption.label"
            kind="agent"
            :size="20"
            shape="rounded"
            alt=""
          />
        </template>
      </ActionTrigger>
    </template>
    <div v-if="!filteredAgentOptions.length" class="agent-switch-empty" role="status">
      暂无匹配智能体
    </div>
    <button
      v-for="agent in filteredAgentOptions"
      :key="agent.value"
      type="button"
      class="config-dropdown-item"
      :class="{
        selected: agent.value === selectedAgentId,
        disabled: hasActiveThread && agent.value !== selectedAgentId
      }"
      @click="handleAgentSwitch(agent.value, hasActiveThread, isCreatingThread)"
    >
      <FallbackAvatar
        class="config-dropdown-item-icon-image"
        :src="agent.icon"
        :name="agent.label"
        :seed="agent.value || agent.label"
        kind="agent"
        :size="24"
        shape="rounded"
        :alt="`${agent.label}图标`"
      />
      <span class="config-dropdown-item-label" :title="agent.label">{{ agent.label }}</span>
      <span v-if="agent.isBuiltin" class="config-dropdown-item-badge">内置</span>
      <Check v-if="agent.value === selectedAgentId" :size="14" class="config-dropdown-item-check" />
    </button>
    <template #footer>
      <div v-if="hasActiveThread" class="config-dropdown-hint">
        当前对话已绑定智能体，新对话可切换。
      </div>

      <div class="config-dropdown-divider"></div>

      <div class="config-dropdown-actions">
        <button type="button" class="config-dropdown-item action-item" @click="openAgentManagement('edit')">
          <Settings2 :size="15" class="config-dropdown-item-icon" />
          <span class="config-dropdown-item-label">编辑智能体</span>
        </button>
        <button type="button" class="config-dropdown-item action-item" @click="openAgentManagement('create')">
          <Plus :size="15" class="config-dropdown-item-icon" />
          <span class="config-dropdown-item-label">新建智能体</span>
        </button>
      </div>
    </template>
  </ActionDropdown>
  <component
    :is="AgentEditModal"
    v-if="AgentEditModal"
    ref="agentEditModalRef"
    @created="handleAgentCreated"
  />
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, onDeactivated, ref, shallowRef, watch } from 'vue'
import { message } from 'ant-design-vue'
import { Settings2, Check, Plus } from '@lucide/vue'
import { storeToRefs } from 'pinia'
import { useUserStore } from '@/modules/identity'
import ActionDropdown from '@/shared/ui/ActionDropdown.vue'
import ActionTrigger from '@/shared/ui/ActionTrigger.vue'
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'
import { isBuiltinAgent, useAgentStore } from '@/modules/agents/model/agent'

const AgentEditModal = shallowRef(null)
const props = defineProps({
  agentId: { type: String, default: '' },
  hasActiveThread: Boolean,
  isCreatingThread: Boolean,
  startNewSession: { type: Function, required: true }
})
const agentStore = useAgentStore()
const userStore = useUserStore()
const { agents, selectedAgentId: defaultAgentId, isLoadingConfig } = storeToRefs(agentStore)
const selectedAgentId = computed(() => props.agentId || defaultAgentId.value)
const agentEditModalRef = ref(null)
const agentQuickSwitchOptions = computed(() =>
  (agents.value || [])
    .filter((agent) => agent.can_run)
    .map((agent) => ({
      label: agent.name || agent.agent_id,
      value: agent.agent_id,
      icon: agent.icon || '',
      isBuiltin: isBuiltinAgent(agent),
      isDefault: agent.is_default
    }))
)

const currentAgentOption = computed(() =>
  agentQuickSwitchOptions.value.find((agent) => agent.value === selectedAgentId.value)
)

const currentAgentLabel = computed(() => {
  if (isLoadingConfig.value) return '加载中...'
  return currentAgentOption.value?.label || '智能体'
})

const agentSearchKeyword = ref('')
const filteredAgentOptions = computed(() => {
  const keyword = agentSearchKeyword.value.trim().toLocaleLowerCase()
  return agentQuickSwitchOptions.value.filter((agent) =>
    agent.label.toLocaleLowerCase().includes(keyword)
  )
})

const agentDropdownOpen = ref(false)
let pendingOpen = null

/** 组件下载和详情读取都可能跨过一次切换，只取消尚未打开的操作。 */
function cancelOpening() {
  if (!pendingOpen) return
  pendingOpen = null
  void agentEditModalRef.value?.close()
}
watch([selectedAgentId, () => userStore.accessIdentity], cancelOpening, { flush: 'sync' })
onDeactivated(cancelOpening)
onBeforeUnmount(cancelOpening)

const handleAgentSwitch = async (agentId, hasActiveThread, isCreatingThread) => {
  if (!agentId || (agentId === selectedAgentId.value && !isLoadingConfig.value)) return
  if (isCreatingThread) {
    message.info('正在创建新对话，请稍候')
    return
  }
  if (hasActiveThread) {
    message.info('当前对话已绑定智能体，请新建对话后切换')
    return
  }
  try {
    cancelOpening()
    await agentStore.selectAgent(agentId)
    if (defaultAgentId.value === agentId) agentDropdownOpen.value = false
  } catch (error) {
    console.error('切换智能体出错:', error)
    message.error('切换智能体失败')
  }
}

/** 对话页新建可运行的智能体后，用它开始新对话。 */
const handleAgentCreated = async (agent) => {
  if (!agent?.can_run) return
  await agentStore.selectAgent(agent.agent_id)
  await props.startNewSession()
}

const openAgentManagement = async (mode) => {
  agentDropdownOpen.value = false
  const agentId = selectedAgentId.value
  if (mode === 'edit' && !agentId) {
    message.warning('请先选择智能体')
    return
  }
  const request = {}
  pendingOpen = request
  try {
    if (!AgentEditModal.value) {
      const { default: Editor } = await import('./AgentEditModal.vue')
      if (pendingOpen !== request) return
      AgentEditModal.value = Editor
      await nextTick()
    }
    if (pendingOpen !== request) return
    const editor = agentEditModalRef.value
    if (mode === 'create') await editor?.openCreate()
    else await editor?.openEdit(agentId)
  } catch (error) {
    if (pendingOpen === request) {
      message.error(error.message || (mode === 'create' ? '打开新建智能体弹窗失败' : '打开智能体配置失败'))
    }
  } finally {
    if (pendingOpen === request) pendingOpen = null
  }
}
</script>

<style scoped>
.agent-switch-empty {
  padding: 20px 8px;
  color: var(--gray-500);
  text-align: center;
  font-size: 13px;
}
</style>

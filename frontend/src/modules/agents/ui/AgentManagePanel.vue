<script setup>
import { computed, nextTick, onMounted, ref, watch } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { Trash2, SquarePen, Bot, ChevronRight, Copy, Plus, RefreshCw } from '@lucide/vue'
import { useRouter } from 'vue-router'

import { agentApi } from '@/apis/agent_api'
import AgentEditModal from '@/modules/agents/ui/AgentEditModal.vue'
import { isBuiltinAgent, useAgentStore } from '@/modules/agents/model/agent'
import AgentManageFilters from '@/modules/agents/ui/AgentManageFilters.vue'
import AgentManageSplit from '@/modules/agents/ui/AgentManageSplit.vue'
import InfoCard from '@/shared/ui/InfoCard.vue'
import FallbackAvatar from '@/shared/ui/FallbackAvatar.vue'
import PageShoulder from '@/shared/ui/PageShoulder.vue'
import { copyTextToClipboard } from '@/shared/lib/clipboard'
import ExtensionCardGrid from '@/modules/extensions/ui/ExtensionCardGrid.vue'
import { normalizeAgentBackendOption } from '@/modules/agents/model/agentConfigUtils'
import { filterAndSortAgents } from '@/modules/agents/model/agentOrder'
import { getShareConfigLabel } from '@/modules/agents/model/shareConfig'

const props = defineProps({
  focusAgent: { type: String, default: '' }
})
const agentStore = useAgentStore()
const router = useRouter()
const agentLoading = ref(false)
const searchQuery = ref('')
const visibilityFilter = ref('all')

const agentBackendOptions = ref([])
const managedAgents = ref([])
const agentPanelRef = ref(null)
const agentEditModalRef = ref(null)
const toolbarRef = ref(null)
const selectedAgentId = computed(() => agentEditModalRef.value?.inlineAgentId || '')

/** 按需复制对接标识，卡片优先展示名称和用途。 */
const copyAgentId = async (agent) => {
  try {
    await copyTextToClipboard(agent.agent_id)
    message.success('智能体 ID 已复制')
  } catch {
    message.error('复制失败，请检查浏览器剪贴板权限')
  }
}

const filteredAgents = computed(() => filterAndSortAgents(managedAgents.value, searchQuery.value))

const visibleAgents = computed(() =>
  visibilityFilter.value === 'all'
    ? filteredAgents.value
    : filteredAgents.value.filter((agent) => agent.visibility === visibilityFilter.value)
)

const visibilityFilterOptions = computed(() => [
  { value: 'all', label: '全部', count: managedAgents.value.length },
  {
    value: 'shared',
    label: '共享',
    count: managedAgents.value.filter((agent) => agent.visibility === 'shared').length
  },
  {
    value: 'private',
    label: '私有',
    count: managedAgents.value.filter((agent) => agent.visibility === 'private').length
  }
])

const canManageAgent = (agent) => !!agent?.can_manage
/** 返回智能体共享范围的简短展示文案。 */
const getAgentShareLabel = (agent) =>
  agent?.visibility === 'private'
    ? '私有'
    : getShareConfigLabel(agent?.share_config, agent?.share_config_invalid)

// ============ Agent Operations ============
const loadAgentBackends = async () => {
  try {
    const response = await agentApi.getAgentBackends()
    agentBackendOptions.value = (response.backends || [])
      .filter((backend) => backend.can_create)
      .map(normalizeAgentBackendOption)
  } catch (error) {
    message.error(error.message || '加载智能体后端失败')
  }
}

const loadAgents = async () => {
  agentLoading.value = true
  try {
    const response = await agentApi.getAgents()
    managedAgents.value = response.agents || []
  } finally {
    agentLoading.value = false
  }
}

const refreshAgents = async () => {
  try {
    await loadAgents()
  } catch (error) {
    message.error(error.message || '加载智能体失败')
  }
}

const handleAgentSaved = async () => {
  try {
    await refreshAgentLists()
  } catch (error) {
    message.error(error.message || '刷新智能体列表失败')
  }
}

/** 创建沿用弹窗，先处理当前编辑草稿。 */
const openCreateAgentModal = async () => {
  const editor = agentEditModalRef.value
  if (await editor?.close()) editor.openCreate()
}

/** 读取下一个智能体时保留当前详情与列表。 */
const openAgentEditor = async (agent) => {
  const editor = agentEditModalRef.value
  const slug = typeof agent === 'string' ? agent : agent.agent_id
  if (!editor || slug === selectedAgentId.value) return
  try {
    await editor.openEdit(agent)
  } catch (error) {
    message.error(error.message || '打开智能体配置失败')
  }
}

/** 详情关闭后恢复卡片焦点，筛选隐藏卡片时回到搜索框。 */
const restoreListFocus = async (agentId) => {
  await nextTick()
  const panel = agentPanelRef.value
  const cardButton = panel?.querySelector(`[data-agent-id="${CSS.escape(agentId)}"] .info-card-name:not(:disabled)`)
  if (cardButton) cardButton.focus()
  else await toolbarRef.value?.focusSearch()
}

defineExpose({ beforeLeave: () => agentEditModalRef.value?.close() ?? true, loading: agentLoading })

const openAgentChat = (agent) => {
  if (!agent?.agent_id || !agent.can_run) return
  router.push({ name: 'AgentComp', query: { agent_id: agent.agent_id } })
}

const refreshAgentLists = async () => {
  await Promise.all([loadAgents(), agentStore.fetchAgents()])
}

const deleteAgent = async (agent) => {
  if (isBuiltinAgent(agent)) {
    message.warning('内置智能体不能删除')
    return
  }
  Modal.confirm({
    title: `删除 ${agent.name}`,
    content: '删除后不可恢复，已绑定该智能体的历史对话仍保留原始绑定信息。',
    okText: '删除',
    okType: 'danger',
    cancelText: '取消',
    async onOk() {
      try {
        await agentApi.deleteAgent(agent.agent_id)
        await refreshAgentLists()
        message.success('智能体已删除')
      } catch (error) {
        message.error(error.message || '删除智能体失败')
      }
    }
  })
}

watch(
  () => props.focusAgent,
  (slug) => {
    if (slug && managedAgents.value.length) void openAgentEditor(slug)
  }
)

onMounted(async () => {
  const results = await Promise.allSettled([loadAgentBackends(), loadAgents()])
  if (props.focusAgent) await openAgentEditor(props.focusAgent)
  const failedLoad = results.find((result) => result.status === 'rejected')
  if (failedLoad) {
    message.error(failedLoad.reason?.message || '加载智能体失败')
  }
})
</script>

<template>
  <div ref="agentPanelRef" class="agent-manage-panel">
    <Teleport defer to="#extensions-header-actions">
      <PageShoulder
        ref="toolbarRef"
        v-model:search="searchQuery"
        inline
        search-placeholder="搜索智能体..."
      >
        <template #actions>
          <a-tooltip title="刷新智能体" placement="bottom">
            <a-button
              class="yuxi-refresh-button lucide-icon-btn"
              aria-label="刷新智能体"
              :disabled="agentLoading"
              @click="refreshAgents"
            >
              <RefreshCw
                :size="14"
                class="page-shoulder-refresh-icon"
                :class="{ 'is-spinning': agentLoading }"
              />
            </a-button>
          </a-tooltip>
          <a-button type="primary" class="lucide-icon-btn" @click="openCreateAgentModal">
            <Plus :size="14" />
            <span>新增智能体</span>
          </a-button>
        </template>
      </PageShoulder>
    </Teleport>

    <AgentManageSplit list-label="智能体列表" :expanded="Boolean(selectedAgentId)">
      <AgentManageFilters
        v-model="visibilityFilter"
        :options="visibilityFilterOptions"
        aria-label="智能体范围筛选"
      />

      <div v-if="!visibleAgents.length" class="agent-empty-state">
        <a-empty
          :image="false"
          :description="searchQuery || visibilityFilter !== 'all' ? '没有匹配的智能体' : '暂无智能体'"
        />
      </div>

      <div v-else-if="selectedAgentId" class="agent-compact-list">
        <button
          v-for="agent in visibleAgents"
          :key="agent.agent_id"
          type="button"
          class="manage-split-row"
          :aria-current="agent.agent_id === selectedAgentId ? 'true' : undefined"
          :disabled="!canManageAgent(agent)"
          @click="openAgentEditor(agent)"
        >
          <span class="agent-row-summary">
            <FallbackAvatar
              :src="agent.icon"
              :name="agent.name || agent.agent_id"
              :seed="agent.agent_id || agent.name"
              kind="agent"
              :size="32"
              shape="rounded"
              alt=""
            />
            <span class="agent-row-copy">
              <strong :title="agent.name">{{ agent.name }}</strong>
              <small v-if="agent.description">{{ agent.description }}</small>
            </span>
          </span>
          <span class="agent-row-share">{{ getAgentShareLabel(agent) }}</span>
        </button>
      </div>

      <template v-else>
        <ExtensionCardGrid :min-width="320">
          <InfoCard
            v-for="agent in visibleAgents"
            :key="agent.agent_id"
            :data-agent-id="agent.agent_id"
            :title="agent.name"
            :clickable="canManageAgent(agent)"
            :description="agent.description || '暂无描述'"
            :default-icon="Bot"
            :tags="[{ name: getAgentShareLabel(agent), color: 'gray' }]"
            class="config-card agent-card"
            @click="canManageAgent(agent) && openAgentEditor(agent)"
          >
            <template #icon>
              <FallbackAvatar
                class="agent-card-icon-image"
                :src="agent.icon"
                :name="agent.name || agent.agent_id"
                :seed="agent.agent_id || agent.name"
                kind="agent"
                :size="40"
                shape="rounded"
                :alt="`${agent.name || '智能体'}图标`"
              />
            </template>

            <template #card-more-action-corner>
              <a-menu>
                <a-menu-item key="copy" @click.stop="copyAgentId(agent)">
                  <span class="lucide-menu-item"><Copy :size="14" /><span>复制 ID</span></span>
                </a-menu-item>
                <a-menu-item v-if="canManageAgent(agent)" key="edit" @click.stop="openAgentEditor(agent)">
                  <span class="lucide-menu-item">
                    <SquarePen :size="14" />
                    <span>编辑智能体</span>
                  </span>
                </a-menu-item>
                <a-menu-item
                  v-if="canManageAgent(agent)"
                  key="delete"
                  :disabled="isBuiltinAgent(agent)"
                  :danger="!isBuiltinAgent(agent)"
                  @click.stop="deleteAgent(agent)"
                >
                  <span class="lucide-menu-item">
                    <Trash2 :size="14" />
                    <span>删除智能体</span>
                  </span>
                </a-menu-item>
              </a-menu>
            </template>

            <template #tag-actions>
              <a-button
                v-if="agent.can_run"
                type="text"
                size="small"
                class="agent-chat-entry"
                @click.stop="openAgentChat(agent)"
              >
                去对话
                <ChevronRight :size="14" />
              </a-button>
            </template>
          </InfoCard>
        </ExtensionCardGrid>
      </template>
      <template #detail>
        <AgentEditModal
          ref="agentEditModalRef"
          :backend-options="agentBackendOptions"
          inline
          @saved="handleAgentSaved"
          @detail-closed="restoreListFocus"
        />
      </template>
    </AgentManageSplit>
  </div>
</template>

<style lang="less" scoped>
.agent-manage-panel {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}

.agent-compact-list {
  display: grid;
  gap: 4px;
  padding: 8px 12px;
}

.agent-row-summary {
  display: flex;
  align-items: center;
  gap: 10px;
  min-width: 0;
}

.agent-row-copy {
  display: grid;
  gap: 3px;
  min-width: 0;

  strong,
  small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  strong {
    color: var(--gray-900);
    font-size: 13px;
    font-weight: 600;
  }

  small {
    color: var(--gray-600);
    font-size: 12px;
  }
}

.agent-row-share {
  color: var(--gray-500);
  font-size: 11px;
}

.agent-empty-state {
  display: flex;
  align-items: center;
  justify-content: center;
  padding: 100px 20px;
  text-align: center;
}

.agent-card-icon-image {
  display: block;
  width: 100%;
  height: 100%;
  border: 0;
}

.agent-card :deep(.info-card-tags) {
  justify-content: flex-start;
  margin-top: auto;
}

.agent-chat-entry {
  display: inline-flex;
  align-items: center;
  min-width: auto;
  height: 24px;
  padding: 0 2px;
  border: 0;
  border-radius: 4px;
  background: transparent;
  box-shadow: none;
  color: var(--gray-600);
  font-size: 12px;
  gap: 4px;

  &:hover {
    border: 0;
    background: transparent;
    box-shadow: none;
    color: var(--main-700);
  }

  &:focus:not(:focus-visible) {
    outline: none;
  }

  &:focus-visible {
    outline: 2px solid var(--main-200);
    outline-offset: 2px;
  }
}
</style>

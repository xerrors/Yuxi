<script setup>
import { ref } from 'vue'
import { useRouter } from 'vue-router'
import { Plus, RefreshCw } from '@lucide/vue'
import PageHeader from '@/shared/ui/PageHeader.vue'
import PageShoulder from '@/shared/ui/PageShoulder.vue'

const router = useRouter()
const toolbar = ref(null)
const search = defineModel('search', { type: String, required: true })
const tabs = [
  { key: 'agents', label: '智能体列表' },
  { key: 'schedules', label: '定时任务' }
]

const props = defineProps({
  activeKey: { type: String, required: true },
  searchLabel: { type: String, required: true },
  refreshLabel: { type: String, required: true },
  createLabel: { type: String, required: true },
  loading: { type: Boolean, default: false },
  saving: { type: Boolean, default: false }
})
defineEmits(['refresh', 'create'])
defineExpose({ focusSearch: () => toolbar.value?.focusSearch() })

function changeTab(tab) {
  if (tab === props.activeKey) return
  router.replace({ name: 'AgentManageComp', query: tab === 'schedules' ? { tab } : {} })
}
</script>

<template>
  <PageHeader
    class="agent-manage-header"
    title="专家智能体"
    :tabs="tabs"
    :active-key="activeKey"
    :loading="loading || saving"
    aria-label="专家智能体视图切换"
    show-border
    @update:active-key="changeTab"
  >
    <template #actions>
      <PageShoulder ref="toolbar" v-model:search="search" :search-placeholder="searchLabel" inline>
        <template #actions>
          <a-tooltip :title="refreshLabel" placement="bottom">
            <a-button
              class="yuxi-refresh-button lucide-icon-btn"
              :disabled="loading"
              :aria-label="refreshLabel"
              @click="$emit('refresh')"
            >
              <RefreshCw :size="14" :class="{ 'yuxi-rotate': loading }" aria-hidden="true" />
            </a-button>
          </a-tooltip>
          <a-button type="primary" class="lucide-icon-btn" @click="$emit('create')">
            <Plus :size="14" aria-hidden="true" />
            {{ createLabel }}
          </a-button>
        </template>
      </PageShoulder>
    </template>
  </PageHeader>
</template>

<style lang="less" scoped>
.agent-manage-header :deep(.page-header-right) {
  flex: 1 1 310px;
  min-width: 0;
  justify-content: flex-end;
  container-type: inline-size;
}
</style>

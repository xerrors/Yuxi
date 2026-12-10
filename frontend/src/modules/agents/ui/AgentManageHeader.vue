<script setup>
import { Plus, RefreshCw, Search } from '@lucide/vue'
import PageHeader from '@/shared/ui/PageHeader.vue'

const search = defineModel('search', { type: String, required: true })

defineProps({
  title: { type: String, default: '' },
  searchLabel: { type: String, required: true },
  refreshLabel: { type: String, required: true },
  createLabel: { type: String, required: true },
  loading: { type: Boolean, default: false },
  saving: { type: Boolean, default: false }
})
defineEmits(['refresh', 'create'])
</script>

<template>
  <PageHeader
    class="agent-manage-header"
    :title="title"
    :loading="loading || saving"
    show-border
  >
    <template #actions>
      <a-input
        v-model:value="search"
        class="agent-header-search"
        :aria-label="searchLabel"
        :placeholder="searchLabel"
        allow-clear
      >
        <template #prefix><Search :size="14" class="search-icon" aria-hidden="true" /></template>
      </a-input>
      <a-button
        class="yuxi-refresh-button lucide-icon-btn"
        :disabled="loading"
        :aria-label="refreshLabel"
        @click="$emit('refresh')"
      >
        <RefreshCw :size="14" :class="{ 'yuxi-rotate': loading }" aria-hidden="true" />
      </a-button>
      <a-button type="primary" class="lucide-icon-btn" @click="$emit('create')">
        <Plus :size="14" aria-hidden="true" />
        {{ createLabel }}
      </a-button>
    </template>
  </PageHeader>
</template>

<style lang="less" scoped>
.agent-manage-header {
  min-height: calc(var(--sidebar-page-heading-height) + 1px);
  padding-block: 6px;

  :deep(.page-header-right) {
    flex: 1 1 310px;
    justify-content: flex-end;
  }
}

.agent-header-search {
  flex: 1 1 132px;
  max-width: 280px;
  min-width: 0;
  padding-inline: 10px;

  .search-icon {
    color: var(--gray-400);
  }

  :deep(.ant-input-prefix) {
    margin-right: 8px;
  }
}
</style>

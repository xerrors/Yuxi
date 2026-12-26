<script setup>
import { computed, nextTick, ref } from 'vue'
import { RefreshCw, Search } from '@lucide/vue'

const search = defineModel('search', { type: String, default: '' })

defineProps({
  searchLabel: { type: String, required: true },
  refreshLabel: { type: String, required: true },
  loading: { type: Boolean, default: false },
  compactSearch: { type: Boolean, default: false }
})
const emit = defineEmits(['refresh'])
const searching = ref(false)
const field = ref(null)
const trigger = ref(null)

/** 有查询词时保持展开：容器变窄也不能让过滤条件变成看不见的状态。 */
const expanded = computed(() => searching.value || search.value.trim() !== '')

/** 窄栏下搜索框收成图标按钮，展开后接管整行；宽栏始终是输入框。 */
function openSearch() {
  searching.value = true
  void nextTick(() => field.value?.focus())
}

function closeSearch() {
  searching.value = false
  void nextTick(() => trigger.value?.focus())
}

function onBlur() {
  if (!search.value.trim()) searching.value = false
}

function onKeydown(event) {
  if (event.key !== 'Escape' || !expanded.value) return
  event.stopPropagation()
  if (search.value) {
    search.value = ''
    searching.value = true
    return
  }
  closeSearch()
}

defineExpose({ focusSearch: openSearch })
</script>

<template>
  <div class="list-toolbar" :class="{ 'is-searching': expanded, 'is-compact': compactSearch }">
    <div class="list-toolbar-controls">
      <slot name="controls" />
    </div>
    <div class="list-toolbar-tools">
      <div class="list-toolbar-query">
        <a-input
          ref="field"
          v-model:value="search"
          class="list-toolbar-search"
          allow-clear
          :aria-label="searchLabel"
          :placeholder="searchLabel"
          @blur="onBlur"
          @keydown="onKeydown"
        >
          <template #prefix><Search :size="14" class="search-icon" aria-hidden="true" /></template>
        </a-input>
        <button
          ref="trigger"
          type="button"
          class="list-toolbar-icon-button list-toolbar-search-trigger"
          :aria-label="searchLabel"
          :title="searchLabel"
          @click="openSearch"
        >
          <Search :size="14" aria-hidden="true" />
        </button>
        <button
          type="button"
          class="list-toolbar-icon-button"
          :aria-label="refreshLabel"
          :title="refreshLabel"
          :disabled="loading"
          @click="emit('refresh')"
        >
          <RefreshCw :size="14" :class="{ 'yuxi-rotate': loading }" aria-hidden="true" />
        </button>
      </div>
      <slot name="actions" />
    </div>
  </div>
</template>

<style scoped>
.list-toolbar {
  container-type: inline-size;
  position: sticky;
  top: 0;
  z-index: 2;
  display: flex;
  flex: none;
  flex-wrap: wrap;
  align-items: center;
  column-gap: 12px;
  row-gap: 6px;
  padding: 8px var(--toolbar-inline-padding, var(--page-padding));
  border-bottom: 1px solid var(--border-surface);
  background: var(--bg-page);
}

/* 首个控件的文字或图标落在内容边，与列表和卡片左缘对齐。 */
.list-toolbar-controls {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
  min-width: 0;
  margin-inline-start: -8px;
}

.list-toolbar-tools {
  display: flex;
  align-items: center;
  gap: 12px;
  min-width: 0;
  margin-inline-start: auto;
}

/* 查询工具组内部 4px，与主操作拉开到 12px。 */
.list-toolbar-query {
  display: flex;
  align-items: center;
  gap: 4px;
  min-width: 0;
}

.list-toolbar-search {
  flex: 0 1 220px;
  min-width: 140px;
  border-radius: var(--radius-control);
}

.list-toolbar-search .search-icon {
  color: var(--color-text-tertiary);
}

.list-toolbar-icon-button {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  width: 32px;
  height: 32px;
  padding: 0;
  border: 1px solid var(--gray-200);
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  transition:
    background-color 0.16s ease,
    color 0.16s ease,
    border-color 0.16s ease;
}

.list-toolbar-icon-button:hover:not(:disabled) {
  background: var(--gray-50);
  color: var(--color-text);
}

.list-toolbar-icon-button:active:not(:disabled) {
  background: var(--gray-150);
}

.list-toolbar-icon-button:disabled {
  opacity: 0.5;
  cursor: default;
}

.list-toolbar-icon-button:focus-visible {
  outline: 2px solid var(--main-color);
  outline-offset: 2px;
}

.list-toolbar-search-trigger {
  display: none;
}

/* 右侧详情展开时列表变窄，搜索同样收成按钮；容器仍有富余，展开后按常规宽度显示。 */
.list-toolbar.is-compact:not(.is-searching) .list-toolbar-search {
  display: none;
}

.list-toolbar.is-compact:not(.is-searching) .list-toolbar-search-trigger {
  display: inline-flex;
}

/* 窄栏：搜索收成图标按钮；展开后输入框接管剩余行宽，未选中的筛选项让位，当前筛选仍然可见。 */
@container (max-width: 800px) {
  .list-toolbar:not(.is-searching) .list-toolbar-search {
    display: none;
  }

  .list-toolbar:not(.is-searching) .list-toolbar-search-trigger {
    display: inline-flex;
  }

  .list-toolbar.is-searching :deep(.agent-manage-filters button:not([aria-pressed='true'])) {
    display: none;
  }

  .list-toolbar.is-searching .list-toolbar-tools,
  .list-toolbar.is-searching .list-toolbar-query {
    flex: 1;
  }

  .list-toolbar.is-searching .list-toolbar-search {
    flex: 1 1 auto;
    min-width: 0;
  }
}
</style>

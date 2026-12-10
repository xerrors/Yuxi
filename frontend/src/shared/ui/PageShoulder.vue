<template>
  <div ref="shoulderRef" class="page-shoulder" :class="{ 'page-shoulder--inline': inline }">
    <div class="page-shoulder-left">
      <a-input
        v-if="!$slots.search"
        ref="searchInputRef"
        v-model:value="searchModel"
        :placeholder="searchPlaceholder"
        :aria-label="searchPlaceholder"
        allow-clear
        class="search-input"
        :class="{ 'is-expanded': searchExpanded }"
        @keydown.esc="collapseSearch"
      >
        <template #prefix><Search :size="14" class="text-muted" /></template>
      </a-input>
      <a-button
        v-if="inline && !$slots.search"
        ref="searchTriggerRef"
        class="search-trigger lucide-icon-btn"
        :class="{ 'is-expanded': searchExpanded, 'has-query': !!searchModel }"
        :aria-label="searchTriggerLabel"
        :aria-expanded="searchExpanded"
        @click="openSearch"
      >
        <Search :size="14" />
      </a-button>
      <slot name="search" />
      <slot name="filters" />
    </div>
    <div v-if="$slots.actions" class="page-shoulder-right">
      <slot name="actions" />
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, ref, watch } from 'vue'
import { Search } from '@lucide/vue'

const searchModel = defineModel('search', { type: String, default: '' })

defineProps({
  searchPlaceholder: { type: String, default: '搜索...' },
  inline: { type: Boolean, default: false }
})

const shoulderRef = ref(null)
const searchInputRef = ref(null)
const searchTriggerRef = ref(null)
const searchExpanded = ref(false)

const searchInputElement = () => searchInputRef.value?.$el?.querySelector?.('input')
const searchTriggerLabel = computed(() =>
  searchModel.value ? `搜索，当前筛选：${searchModel.value}` : '搜索'
)

/** 窄宽度下搜索收成图标按钮，展开后把焦点交给输入框。 */
const openSearch = async () => {
  searchExpanded.value = true
  await nextTick()
  searchInputElement()?.focus()
}

/** 收起搜索；输入框被隐藏且焦点无处可去时，把焦点交给图标按钮。 */
const collapseSearch = async () => {
  const input = searchInputElement()
  const hadFocus = !!input && document.activeElement === input
  searchExpanded.value = false
  await nextTick()
  if (input?.offsetParent !== null) return
  // 点到按钮或链接时焦点已落在那里，不抢回来。
  if (hadFocus || document.activeElement === document.body) {
    searchTriggerRef.value?.$el?.focus?.()
  }
}

// 失焦不能直接收起：blur 发生在 mousedown，布局变化会让随后的 click 落空。
const handleOutsideClick = (event) => {
  if (shoulderRef.value?.contains(event.target)) return
  // 筛选弹出层挂在 body 上，选中选项不算离开工具栏。
  if (event.target?.closest?.('.ant-select-dropdown')) return
  collapseSearch()
}

watch(searchExpanded, (expanded) => {
  if (expanded) document.addEventListener('click', handleOutsideClick)
  else document.removeEventListener('click', handleOutsideClick)
})
onBeforeUnmount(() => document.removeEventListener('click', handleOutsideClick))

/** 面板在列表变化后把焦点交回搜索；窄宽度收起时落到图标按钮。 */
const focusSearch = async () => {
  await nextTick()
  const input = searchInputElement()
  if (input && input.offsetParent !== null) input.focus()
  else searchTriggerRef.value?.$el?.focus?.()
}

defineExpose({ focusSearch })
</script>

<style lang="less" scoped>
.page-shoulder {
  display: flex;
  align-items: center;
  justify-content: space-between;
  flex-wrap: wrap;
  gap: 16px;
  padding: 16px var(--page-padding) 0;

  &-left {
    min-width: 0;
    max-width: 100%;
    display: flex;
    align-items: center;
    gap: 8px;
  }

  &-right {
    min-width: 0;
    max-width: 100%;
    flex-wrap: wrap;
    justify-content: flex-end;
    margin-left: auto;
    display: flex;
    align-items: center;
    gap: 8px;
  }
}

.search-input {
  width: 280px;
  max-width: 100%;
  height: 32px;
  padding: 0 10px;
  display: flex;
  align-items: center;

  :deep(.ant-input-prefix) {
    margin-right: 8px;
  }

  :deep(.ant-input) {
    height: 100%;
  }
}

.search-trigger {
  display: none;
  width: 32px;
  height: 32px;
  padding: 0;
  flex: 0 0 auto;

  &.has-query {
    color: var(--main-color);
  }
}

// 放进页头操作区时不再自带留白，整组靠右；搜索框不收缩，放不下时由按钮换行。
.page-shoulder--inline {
  flex: 0 1 auto;
  min-width: 0;
  gap: 8px;
  padding: 0;

  .page-shoulder-left {
    flex: 0 0 auto;
  }

  .page-shoulder-right {
    flex: 0 0 auto;
  }

  .search-input {
    flex: 0 0 auto;
    width: 280px;
    max-width: 100%;
  }
}

// 页头操作区窄到放不下搜索框时收成图标按钮，点击后再展开。
@container (max-width: 420px) {
  .page-shoulder--inline {
    .search-input:not(.is-expanded) {
      display: none;
    }

    .search-trigger:not(.is-expanded) {
      display: inline-flex;
    }
  }
}

.text-muted {
  color: var(--gray-400);
}

</style>

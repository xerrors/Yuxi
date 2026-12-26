<script setup>
const activeFilter = defineModel({ type: String, required: true })

defineProps({
  options: { type: Array, required: true }
})
</script>

<template>
  <div class="agent-manage-filters" role="group">
    <button
      v-for="option in options"
      :key="option.value"
      type="button"
      :aria-pressed="activeFilter === option.value"
      @click="activeFilter = option.value"
    >
      <component :is="option.icon" v-if="option.icon" :size="16" aria-hidden="true" />
      {{ option.label }} <span v-if="option.count !== undefined">{{ option.count }}</span>
    </button>
  </div>
</template>

<style scoped lang="less">
/* 只负责一组按下态按钮，间距与底色由所在工具栏决定。 */
.agent-manage-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;

  button {
    display: inline-flex;
    min-height: 32px;
    padding: 0 8px;
    border: 0;
    border-radius: var(--radius-control);
    background: transparent;
    color: var(--color-text-secondary);
    font: inherit;
    font-size: 13px;
    white-space: nowrap;
    cursor: pointer;
    align-items: center;
    gap: 6px;
    transition:
      background-color 0.16s ease,
      color 0.16s ease;

    &:hover {
      background: var(--gray-50);
      color: var(--color-text);
    }

    &[aria-pressed='true'] {
      background: var(--gray-100);
      color: var(--color-text);
    }

    &:active:not([aria-pressed='true']) {
      background: var(--gray-150);
    }

    &:focus-visible {
      outline: 2px solid var(--main-color);
      outline-offset: 2px;
    }

    span {
      color: var(--color-text-tertiary);
      font-size: 11px;
      font-variant-numeric: tabular-nums;
    }
  }
}

/* 工具栏很窄时计数让位，筛选与操作仍留在同一行；搜索降级在 800px，计数还能再撑一段。 */
@container (max-width: 600px) {
  .agent-manage-filters span {
    display: none;
  }
}
</style>

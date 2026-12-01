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
      {{ option.label }} <span>{{ option.count }}</span>
    </button>
  </div>
</template>

<style scoped lang="less">
.agent-manage-filters {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px;
  padding: 10px 14px 12px;
  background: var(--gray-0);

  button {
    display: inline-flex;
    min-height: 28px;
    padding: 0 8px;
    border: 0;
    border-radius: 5px;
    background: transparent;
    color: var(--gray-500);
    font: inherit;
    font-size: 12px;
    cursor: pointer;
    align-items: center;
    gap: 5px;

    &:hover,
    &[aria-pressed='true'] {
      background: var(--gray-50);
      color: var(--gray-900);
    }

    &:focus-visible {
      outline: 2px solid var(--main-color);
      outline-offset: 2px;
    }

    span {
      color: var(--gray-400);
      font-variant-numeric: tabular-nums;
    }
  }
}
</style>

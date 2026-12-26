<script setup>
defineProps({
  expanded: { type: Boolean, default: false },
  hideList: { type: Boolean, default: false },
  listLabel: { type: String, required: true }
})
</script>

<template>
  <section class="manage-split" :class="{ 'has-detail': expanded }">
    <aside v-show="!hideList" class="manage-split-list" :aria-label="listLabel">
      <slot />
    </aside>
    <slot name="detail" />
  </section>
</template>

<style scoped lang="less">
.manage-split {
  --manage-detail-width: 60%;
  --manage-split-duration: 160ms;
  --manage-split-easing: cubic-bezier(0.16, 1, 0.3, 1);

  position: relative;
  display: flex;
  flex: 1;
  width: 100%;
  min-height: 0;
  overflow: hidden;
  color: var(--gray-1000);
}

.manage-split-list {
  display: flex;
  flex: 0 0 100%;
  flex-direction: column;
  min-width: 0;
  height: 100%;
  overflow-y: auto;
  border-right: 1px solid transparent;
  transition:
    flex-basis var(--manage-split-duration) var(--manage-split-easing),
    border-color var(--manage-split-duration) ease;
}

.has-detail .manage-split-list {
  flex-basis: calc(100% - var(--manage-detail-width));
  border-right-color: var(--gray-150);
}

.has-detail :deep(.manage-split-detail) {
  flex: 0 0 var(--manage-detail-width);
  width: var(--manage-detail-width);
}

.manage-split :deep(.manage-split-row) {
  display: grid;
  width: 100%;
  min-height: 60px;
  padding: 10px 12px;
  border: 1px solid transparent;
  border-radius: 9px;
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: left;
  cursor: pointer;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: center;
  column-gap: 10px;
  transition:
    background-color 120ms ease,
    border-color 120ms ease;

  &:hover:not(:disabled) {
    background: var(--gray-50);
  }

  &[aria-current='true'] {
    border-color: var(--gray-300);
    background: var(--gray-0);
  }

  &:disabled {
    cursor: default;
  }

  &:focus-visible {
    outline: 2px solid var(--main-color);
    outline-offset: -2px;
  }
}

@container (max-width: 1040px) {
  .manage-split.has-detail {
    display: block;
  }

  .has-detail .manage-split-list {
    display: none;
  }

  .has-detail :deep(.manage-split-detail) {
    width: 100%;
    height: 100%;
  }
}

@media (prefers-reduced-motion: reduce) {
  .manage-split-list {
    transition: none;
  }
}
</style>

<template>
  <aside class="page-sidebar" :aria-label="title">
    <strong class="page-sidebar-heading">{{ title }}</strong>
    <nav class="page-sidebar-nav" :aria-label="navLabel">
      <slot />
    </nav>
    <div v-if="$slots.footer" class="page-sidebar-footer">
      <slot name="footer" />
    </div>
  </aside>
</template>

<script setup>
defineProps({
  title: { type: String, required: true },
  navLabel: { type: String, required: true }
})
</script>

<style scoped lang="less">
.page-sidebar {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  background: var(--gray-10);
  border-right: 1px solid var(--gray-150);
}

.page-sidebar-heading {
  flex: none;
  display: flex;
  align-items: center;
  min-height: var(--sidebar-page-heading-height);
  padding: 8px 12px;
  color: var(--gray-1000);
  font-size: 16px;
}

.page-sidebar-nav {
  flex: 1;
  min-height: 0;
  padding: 0 8px 16px;
  overflow-y: auto;

  :deep(.page-sidebar-item) {
    display: flex;
    align-items: center;
    gap: 9px;
    min-height: 36px;
    width: 100%;
    padding: 6px 10px;
    border: 0;
    border-radius: 6px;
    background: transparent;
    color: var(--gray-800);
    text-align: left;
    font: inherit;
    font-size: 13px;
    cursor: pointer;

    &:hover {
      background: var(--gray-50);
    }

    &[aria-current] {
      background: var(--gray-100);
      color: var(--gray-1000);
      font-weight: 600;
    }

    &:focus-visible {
      outline: 2px solid var(--main-color);
      outline-offset: -2px;
    }

    svg {
      flex: none;
    }

    span {
      min-width: 0;
      overflow: hidden;
      text-overflow: ellipsis;
      white-space: nowrap;
    }
  }

  :deep(.page-sidebar-group-title) {
    margin: 16px 10px 4px;
    color: var(--gray-600);
    font-size: 12px;
  }
}

.page-sidebar-footer {
  flex: none;
  padding: 10px 12px 12px;
  border-top: 1px solid var(--gray-150);
}
</style>

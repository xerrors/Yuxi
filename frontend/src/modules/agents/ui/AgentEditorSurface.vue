<script setup>
defineProps({
  inline: { type: Boolean, default: false },
  open: { type: Boolean, required: true },
  editing: { type: Boolean, default: false },
  title: { type: String, required: true },
  width: { type: Number, default: undefined },
  busy: { type: Boolean, default: false }
})
defineEmits(['cancel', 'after-open-change'])
</script>

<template>
  <Transition name="agent-pane" @before-leave="(pane) => { pane.inert = true }">
    <section v-if="inline && open" class="agent-inline-editor manage-split-detail" aria-label="智能体详情">
      <header class="agent-inline-header">
        <slot name="title" />
      </header>
      <slot />
    </section>
  </Transition>
  <a-modal
    v-if="!inline"
    :open="open"
    class="agent-edit-modal"
    :aria-label="title"
    :class="{ 'create-agent-modal': !editing }"
    :width="width ?? (editing ? 820 : 740)"
    :centered="!editing"
    :footer="$slots.footer ? undefined : null"
    :mask-closable="!busy"
    :keyboard="!busy"
    :closable="false"
    @cancel="$emit('cancel')"
    @after-open-change="$emit('after-open-change', $event)"
  >
    <template #title><slot name="title">{{ title }}</slot></template>
    <template v-if="$slots.footer" #footer><slot name="footer" /></template>
    <slot />
  </a-modal>
</template>

<style scoped lang="less">
.agent-inline-editor {
  display: flex;
  flex-direction: column;
  min-width: 0;
  min-height: 0;
  background: var(--gray-0);
}

.agent-inline-header {
  flex: none;
  padding: 8px var(--page-padding);
  border-bottom: 1px solid var(--gray-150);
}

/* 编辑区在列表宽度变化时保持表单的排版。 */
.agent-pane-leave-active {
  flex: 0 0 var(--manage-detail-width);
  width: var(--manage-detail-width);
  pointer-events: none;
}

@container (max-width: 1040px) {
  .agent-inline-editor {
    position: absolute;
    inset: 0;
    width: 100%;
  }
}

@media (prefers-reduced-motion: no-preference) {
  .agent-pane-enter-active,
  .agent-pane-leave-active {
    transition:
      opacity var(--manage-split-duration) ease,
      transform var(--manage-split-duration) var(--manage-split-easing);
  }

  .agent-pane-enter-from,
  .agent-pane-leave-to {
    opacity: 0;
    transform: translateX(10px);
  }
}
:global(.agent-edit-modal .ant-modal-content) {
  overflow: hidden;
  padding: 0;
}

:global(:root.dark .agent-edit-modal .ant-modal-content) {
  border: 0;
  box-shadow: none;
}

:global(.agent-edit-modal .ant-modal-header) {
  margin: 0;
  padding: 10px 24px;
  border-bottom: 1px solid var(--gray-150);
}

:global(.agent-edit-modal:not(.create-agent-modal) .ant-modal-header) {
  padding: 16px 24px;
  border-bottom: 0;
}

:global(.agent-edit-modal .ant-modal-title) {
  width: 100%;
}

:global(.agent-edit-modal .ant-modal-body) {
  padding: 0;
}
:global(.create-agent-modal .ant-modal-header) { padding: 16px 24px 8px; border-bottom: 0; }
@media (max-width: 768px) {
  :global(.create-agent-modal .ant-modal-header) { padding: 8px 16px; }
}

:global(.agent-edit-modal .ant-modal-footer) {
  margin: 0;
  padding: 0 24px 16px;
}
</style>

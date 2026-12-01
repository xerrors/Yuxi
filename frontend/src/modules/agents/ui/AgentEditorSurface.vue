<script setup>
defineProps({
  inline: { type: Boolean, default: false },
  open: { type: Boolean, required: true },
  editing: { type: Boolean, default: false },
  title: { type: String, required: true }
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
    :width="editing ? 820 : 740"
    :centered="!editing"
    :footer="null"
    :closable="false"
    @cancel="$emit('cancel')"
    @after-open-change="$emit('after-open-change', $event)"
  >
    <template #title><slot name="title" /></template>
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
</style>

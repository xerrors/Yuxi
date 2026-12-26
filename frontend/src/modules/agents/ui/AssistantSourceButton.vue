<template>
  <button
    v-if="path"
    type="button"
    class="lucide-icon-btn record-source-button"
    aria-label="查看源文件"
    title="查看源文件"
    @click="$emit('inspect', { kind: 'source', path })"
  >
    <FileText :size="16" aria-hidden="true" />
    <span v-if="!iconOnly">查看源文件</span>
  </button>
</template>

<script setup>
import { FileText } from '@lucide/vue'

defineProps({ iconOnly: Boolean, path: { type: String, default: '' } })
defineEmits(['inspect'])
</script>

<style scoped>
.record-source-button {
  display: inline-flex;
  flex: none;
  align-items: center;
  justify-content: center;
  gap: 6px;
  min-width: 32px;
  min-height: 32px;
  padding: 0 6px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--color-text-secondary);
  cursor: pointer;
  white-space: nowrap;
  font-size: 13px;
}
.record-source-button:hover { background: var(--gray-100); color: var(--main-color); }
.record-source-button:focus-visible { outline: 2px solid var(--main-color); outline-offset: -2px; }
</style>

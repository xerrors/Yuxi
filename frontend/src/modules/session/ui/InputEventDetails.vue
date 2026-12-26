<template>
  <Modal :open="open" :width="560" :footer="null" centered destroy-on-close @update:open="$emit('update:open', $event)">
    <template #title><span class="event-dialog-label"><Bell :size="16" aria-hidden="true" />{{ event.label }}</span></template>
    <h3 class="event-dialog-title">{{ event.title }}</h3>
    <div class="event-dialog-meta">
      <span>{{ event.source }}</span>
      <time v-if="createdAt" :datetime="createdAt">{{ formatDateTime(createdAt) }}</time>
    </div>
    <div class="event-dialog-content">{{ event.content || '暂无更多事件内容' }}</div>
  </Modal>
</template>

<script setup>
import { Modal } from 'ant-design-vue'
import { Bell } from '@lucide/vue'
import { formatDateTime } from '@/shared/lib/time'

defineProps({ open: Boolean, event: { type: Object, required: true }, createdAt: { type: String, default: '' } })
defineEmits(['update:open'])
</script>

<style scoped>
.event-dialog-label { display: inline-flex; align-items: center; gap: 8px; font-size: 14px; }
.event-dialog-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 6px 12px; margin: 4px 0 16px; color: var(--color-text-secondary); font-size: 12px; overflow-wrap: anywhere; }
.event-dialog-title { margin: 12px 0 0; color: var(--color-text); font-size: 18px; font-weight: 600; line-height: 1.5; white-space: pre-wrap; overflow-wrap: anywhere; }
.event-dialog-content { max-height: 50vh; overflow-y: auto; color: var(--color-text); font-size: 14px; line-height: 1.8; white-space: pre-wrap; overflow-wrap: anywhere; }
</style>

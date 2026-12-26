<template>
  <section class="input-event-card" :class="{ 'is-expanded': expanded }" :aria-label="event.label">
    <button type="button" class="input-event-toggle" :aria-expanded="expanded" :aria-controls="previewId" :aria-label="`${expanded ? '收起' : '展开'}${event.label}：${event.title}`" @click="expanded = !expanded">
      <span class="input-event-icon"><Bell :size="14" aria-hidden="true" /></span>
      <span class="input-event-label">{{ event.label }}</span>
      <span class="input-event-source" :title="event.source">{{ event.source }}</span>
      <span v-show="!expanded" class="input-event-summary" :title="event.title">{{ event.title }}</span>
      <time v-if="createdAt" :datetime="createdAt" :title="formatFullDateTime(createdAt)">{{ formatDateTime(createdAt, 'MM-DD HH:mm') }}</time>
      <ChevronDown class="input-event-arrow" :size="14" aria-hidden="true" />
    </button>
    <button v-show="expanded" :id="previewId" type="button" class="input-event-detail" :aria-label="`查看${event.label}详情：${event.title}`" @click="detailsOpen = true">
      <span class="input-event-title">{{ event.title }}</span>
      <span v-if="event.content" class="input-event-content">{{ event.content }}</span>
      <span class="input-event-detail-hint">查看详情 <ChevronRight :size="13" aria-hidden="true" /></span>
    </button>
  </section>
  <InputEventDetails v-model:open="detailsOpen" :event="event" :created-at="createdAt" />
</template>

<script setup>
import { ref, useId } from 'vue'
import { Bell, ChevronDown, ChevronRight } from '@lucide/vue'
import { formatDateTime, formatFullDateTime } from '@/shared/lib/time'
import InputEventDetails from './InputEventDetails.vue'

defineProps({ event: { type: Object, required: true }, createdAt: { type: String, default: '' } })
const detailsOpen = ref(false)
const expanded = ref(false)
const previewId = useId()
</script>

<style scoped>
.input-event-card {
  box-sizing: border-box; width: 100%; border: 1px solid var(--border-surface);
  border-radius: 8px; background: var(--gray-0);
}
.input-event-toggle, .input-event-detail {
  width: 100%; border: 0; background: transparent;
  color: var(--color-text); font: inherit; text-align: left; cursor: pointer;
  transition: background .15s;
}
.input-event-toggle { display: flex; align-items: center; gap: 8px; min-height: 36px; padding: 6px 10px; border-radius: inherit; color: var(--color-text-secondary); font-size: 12px; line-height: 20px; }
.input-event-card.is-expanded .input-event-toggle { border-radius: 8px 8px 0 0; }
.input-event-detail { display: block; padding: 8px 12px 10px; border-top: 1px solid var(--border-surface); border-radius: 0 0 8px 8px; }
.input-event-toggle:hover, .input-event-detail:hover { background: var(--gray-25); }
.input-event-toggle:focus-visible, .input-event-detail:focus-visible { outline: 2px solid var(--main-color); outline-offset: -2px; }
.input-event-icon { display: grid; flex: 0 0 18px; place-items: center; }
.input-event-label { flex-shrink: 0; color: var(--color-text); font-size: 12px; font-weight: 500; white-space: nowrap; }
.input-event-source { min-width: 0; max-width: 26%; overflow: hidden; padding-left: 8px; border-left: 1px solid var(--border-surface); text-overflow: ellipsis; white-space: nowrap; }
.input-event-summary { flex: 1; min-width: 0; overflow: hidden; color: var(--color-text); text-overflow: ellipsis; white-space: nowrap; }
.input-event-toggle time { flex-shrink: 0; margin-left: auto; white-space: nowrap; }
.input-event-arrow { flex-shrink: 0; color: var(--color-text-secondary); transition: transform .15s; }
.input-event-card.is-expanded .input-event-arrow { transform: rotate(180deg); }
.input-event-title, .input-event-content { display: -webkit-box; -webkit-box-orient: vertical; overflow: hidden; white-space: pre-wrap; overflow-wrap: anywhere; line-height: 1.65; }
.input-event-title { font-size: 14px; font-weight: 600; -webkit-line-clamp: 2; }
.input-event-content { margin-top: 4px; color: var(--color-text-secondary); font-size: 13px; -webkit-line-clamp: 3; }
.input-event-detail-hint { display: flex; align-items: center; gap: 2px; margin-top: 8px; color: var(--main-700); font-size: 12px; }
@media (prefers-reduced-motion: reduce) { .input-event-toggle, .input-event-detail, .input-event-arrow { transition: none; } }
</style>

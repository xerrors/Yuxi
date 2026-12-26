<script setup>
import { CornerDownLeft } from '@lucide/vue'
import { assistantScheduleTemplates } from '../model/assistantScheduleTemplates'

const emit = defineEmits(['select'])
</script>

<template>
  <section class="assistant-schedule-recommendations" aria-label="计划任务建议">
    <h3>计划任务建议</h3>
    <p>选中后填入对话草稿，确认后再创建计划。</p>
    <button
      v-for="template in assistantScheduleTemplates"
      :key="template.key"
      type="button"
      :aria-label="`使用${template.title}建议`"
      @click="emit('select', template.prompt)"
    >
      {{ template.title }}
      <CornerDownLeft :size="14" aria-hidden="true" />
      <span>{{ template.description }}</span>
    </button>
  </section>
</template>

<style scoped>
.assistant-schedule-recommendations { margin: 12px 0 16px; padding: 14px 0 8px; border-block: 1px solid var(--border-surface); }
h3 { margin: 0; font: inherit; font-size: 14px; color: var(--color-text); }
p, span { color: var(--color-text-secondary); font-size: 12px; line-height: 18px; }
p { margin: 4px 0 6px; }
button { display: grid; grid-template-columns: 1fr auto; align-items: center; gap: 3px; width: calc(100% + 16px); margin-inline: -8px; padding: 8px; border: 0; border-radius: var(--radius-control); background: transparent; color: var(--color-text); font-size: 13px; text-align: start; cursor: pointer; }
button:hover { background: var(--gray-50); }
button:active { background: var(--gray-100); }
button:focus-visible { outline: 2px solid var(--main-color); }
svg { color: var(--color-text-tertiary); }
span { grid-column: 1 / -1; }
</style>

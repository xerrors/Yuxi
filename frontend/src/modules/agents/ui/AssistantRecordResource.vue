<template>
  <div class="record-resource" :class="{ 'is-compact': compact || isGithubRecord }">
    <a
      v-if="github" class="resource-link github-link" :href="github.url" target="_blank" rel="noopener noreferrer"
      :title="github.name" :aria-label="github.name"
    >{{ githubLabel }}</a>
    <button
      v-else-if="opensDetail" type="button" class="resource-link" :data-resource="resource.ref"
      :aria-label="accessibleTitle" @click="openResource"
    >
      <component :is="icon" :size="15" aria-hidden="true" />
      <span>{{ title }}</span>
      <ChevronRight :size="14" aria-hidden="true" />
    </button>
    <RouterLink v-else-if="internal" class="resource-link" :to="resource.url" :aria-label="accessibleTitle">
      <component :is="icon" :size="15" aria-hidden="true" />
      <span>{{ title }}</span>
      <ArrowUpRight :size="14" aria-hidden="true" />
    </RouterLink>
    <span v-else class="resource-link">
      <component :is="icon" :size="15" aria-hidden="true" />
      {{ title }}
    </span>

    <template v-if="!compact && !isGithubRecord">
      <span v-if="resource.status" class="resource-status" :data-state="resource.status">
        {{ resourceStatusLabel(resource) }}
      </span>
      <div v-if="metadata.details.length" class="resource-meta">
        <span v-for="detail in metadata.details" :key="detail.text" :title="detail.title" :data-tone="detail.tone">
          {{ detail.text }}
        </span>
      </div>
      <span v-for="error in metadata.errors" :key="error" class="resource-error">{{ error }}</span>
    </template>
    <span v-else-if="unavailable && !github" class="resource-unavailable">暂不可用</span>
  </div>
</template>

<script setup>
import { computed } from 'vue'
import {
  AlarmClock, ArrowUpRight, CalendarClock, ChevronRight, Link2, ListTodo, Mail, MessageSquare, Workflow
} from '@lucide/vue'
import { githubLinkFor } from '../model/assistantGithub'
import { resourceMetadata, resourceStatusLabel, resourceTypeLabel } from '../model/assistantRecordResources'

const props = defineProps({
  resource: { type: Object, required: true },
  timezone: { type: String, required: true },
  today: { type: String, required: true },
  githubLinks: { type: Map, required: true },
  compact: Boolean
})
const emit = defineEmits(['open-resource', 'inspect'])
const icons = {
  schedule: CalendarClock, task: ListTodo, thread: MessageSquare,
  input: Workflow, inbox: Mail, wakeup: AlarmClock
}
const icon = computed(() => icons[props.resource.type] || Link2)
const title = computed(() => props.resource.title || resourceTypeLabel(props.resource))
const accessibleTitle = computed(() => [resourceTypeLabel(props.resource), props.resource.title].filter(Boolean).join(' · '))
const unavailable = computed(() => props.resource.status === 'unavailable')
const opensDetail = computed(() => !unavailable.value && ['task', 'inbox'].includes(props.resource.type))
const internal = computed(() => !unavailable.value && props.resource.url?.startsWith('/') && !props.resource.url.startsWith('//'))
const metadata = computed(() => resourceMetadata(props.resource, props.timezone, props.today))
const github = computed(() => githubLinkFor(props.resource, props.githubLinks))
const isGithubRecord = computed(() => Boolean(github.value) && props.resource.type === 'github')
const githubLabel = computed(() => {
  const { name, number } = github.value
  // 关联列表有独立的仓库标题。进展里的同号引用要保留仓库名。
  if (props.compact) return props.githubLinks.get(number) ? number : name
  return isGithubRecord.value ? number : name
})

/** 来信保留精确来源，本地事项沿用工作台详情。 */
function openResource(event) {
  if (props.resource.type === 'inbox') emit('inspect', { kind: 'inbox', id: props.resource.ref.slice('inbox:'.length) })
  else emit('open-resource', props.resource, event.currentTarget)
}
</script>

<style scoped>
.record-resource {
  display: grid;
  grid-template-columns: minmax(0, 1fr) auto;
  align-items: start;
  gap: 3px 8px;
  min-width: 0;
  padding-block: 7px;
  font-size: 13px;
  line-height: 20px;
  overflow-wrap: anywhere;
}
.resource-link {
  display: inline-flex;
  align-items: center;
  justify-self: start;
  gap: 6px;
  max-width: 100%;
  min-width: 0;
  padding: 0;
  border: 0;
  background: transparent;
  color: var(--color-text);
  text-align: start;
  text-decoration: none;
  font: inherit;
}
.resource-link svg { flex: none; color: var(--color-text-secondary); }
.record-resource:not(.is-compact) .resource-link:not(.github-link) { align-items: flex-start; }
.record-resource:not(.is-compact) .resource-link:not(.github-link) svg { margin-block-start: 3px; }
:is(a, button).resource-link { cursor: pointer; }
:is(a, button).resource-link:hover { color: var(--main-700); }
.resource-link:focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
.resource-meta, .resource-error {
  grid-column: 1 / -1;
  margin-inline-start: 21px;
  font-size: 12px;
  line-height: 18px;
  color: var(--color-text-secondary);
}
.resource-meta { display: flex; flex-wrap: wrap; gap: 2px 12px; font-variant-numeric: tabular-nums; }
.github-link ~ :is(.resource-meta, .resource-error) { margin-inline-start: 0; }
.resource-meta [data-tone="warning"] { color: var(--color-warning-900); }
.resource-meta [data-tone="danger"], .resource-error { color: var(--color-error-700); }
.resource-status {
  border-radius: 4px;
  padding: 0 6px;
  background: var(--gray-100);
  color: var(--color-text-secondary);
  font-size: 12px;
  white-space: nowrap;
}
.resource-status:is([data-state='doing'], [data-state='active']) { background: var(--color-primary-50); color: var(--color-primary-900); }
.resource-status:is([data-state='done'], [data-state='completed']) { background: var(--color-success-50); color: var(--color-success-900); }
.resource-status:is([data-state='waiting'], [data-state='blocked'], [data-state='requires_action']) { background: var(--color-warning-50); color: var(--color-warning-900); }
.resource-status:is([data-state='failed'], [data-state='dispatch_failed']) { background: var(--color-error-50); color: var(--color-error-900); }
.github-link { color: var(--main-700); font-variant-numeric: tabular-nums; }
.github-link:hover { text-decoration: underline; }
.is-compact { display: flex; align-items: center; gap: 4px; padding: 0; }
.is-compact .resource-link { padding: 2px 7px; border-radius: var(--radius-control); background: var(--gray-50); font-size: 12px; }
.is-compact :is(a, button).resource-link:hover { background: var(--gray-100); }
.resource-unavailable { color: var(--color-text-secondary); font-size: 12px; }
</style>

<template>
  <article class="record" :aria-labelledby="headingId">
    <header class="record-header">
      <h2 :id="headingId">{{ item.title }}</h2>
      <div class="record-meta">
        <span class="record-status" :data-state="item.status">{{ label(item.status) }}</span>
        <span v-if="owner && !(item.owner === 'user' && item.next)">{{ owner }}</span>
        <span v-if="dueLabel"><CalendarDays :size="14" aria-hidden="true" />{{ dueLabel }}</span>
      </div>
    </header>

    <p v-if="item.description" class="record-description"><AssistantRecordText :parts="workboardTextParts(item.description, githubLinks)" /></p>

    <div v-if="item.next || pendingActions.length" class="record-plan">
      <div v-if="item.next" class="record-next" :class="{ 'needs-user': item.owner === 'user' }">
        <h3>{{ item.owner === 'user' && owner ? '需要你处理' : '下一步' }}</h3>
        <p><AssistantRecordText :parts="workboardTextParts(item.next, githubLinks)" /></p>
      </div>
      <div v-if="pendingActions.length" class="record-actions">
        <RouterLink
          v-for="action in pendingActions" :key="action.ref" class="ant-btn record-action"
          :class="pendingActions.length === 1 ? 'ant-btn-primary' : 'ant-btn-default'" :to="action.url"
        >
          <ArrowUpRight :size="14" aria-hidden="true" />
          <span>{{ actionLabels[action.action_kind] }}<template v-if="pendingActions.length > 1 && action.title"> · {{ action.title }}</template></span>
        </RouterLink>
      </div>
    </div>

    <section v-if="followupGroups.length" class="record-section">
      <h3>跟进安排</h3>
      <component
        :is="group.kind === 'past' ? 'details' : 'div'" v-for="group in followupGroups"
        :key="item.id + group.kind" class="followup-group"
      >
        <summary v-if="group.kind === 'past'">
          <ChevronDown :size="14" aria-hidden="true" />{{ group.label }} · {{ group.entries.length }}
        </summary>
        <AssistantRecordResource
          v-for="resource in group.entries" :key="resource.ref"
          :resource="resource" v-bind="resourceProps"
          @open-resource="forwardResource" @inspect="$emit('inspect', $event)"
        />
      </component>
    </section>

    <section v-if="visibleTimeline.length" class="record-section record-history">
      <h3>进展</h3>
      <section v-for="group in visibleTimeline" :key="group.day" class="history-day">
        <h4>{{ workboardDayLabel(group.day, today) }}</h4>
        <ol class="history-entries">
          <li v-for="change in group.entries" :key="change.key" class="history-entry" :class="{ 'is-target': change.line === line }" :data-timeline-line="change.line" tabindex="-1">
            <time :datetime="change.at">{{ workboardTime(change.at, timezone).slice(-5) }}</time>
            <div class="history-content">
              <p><AssistantRecordText :parts="change.parts" /></p>
              <button
                v-if="change.collapsible && change.line !== line" type="button" class="history-more"
                :aria-expanded="change.open" @click="toggleChange(change)"
              >{{ change.open ? '收起全文' : '展开全文' }}</button>
              <div v-if="change.resources.length" class="history-resources">
                <AssistantRecordResource
                  v-for="resource in change.resources" :key="resource.ref" compact
                  :resource="resource" v-bind="resourceProps"
                  @open-resource="forwardResource" @inspect="$emit('inspect', $event)"
                />
              </div>
            </div>
          </li>
        </ol>
      </section>
      <button v-if="item.timeline.length > 3" type="button" class="record-history-toggle" :aria-expanded="expanded" @click="expanded = !expanded">
        {{ expanded ? '收起历史' : `展开全部 ${item.timeline.length} 条` }}
        <ChevronDown :size="14" aria-hidden="true" />
      </button>
    </section>
    <section v-else-if="item.progress" class="record-section record-progress">
      <h3>最近进展</h3>
      <p><AssistantRecordText :parts="workboardTextParts(item.progress, githubLinks)" /></p>
    </section>

    <MarkdownPreview v-if="item.body" :content="item.body" compact class="record-markdown" />

    <section v-for="group in related" :key="group.label" class="record-section">
      <h3 v-if="group.repository" class="repository-heading">
        <BookMarked :size="15" aria-hidden="true" />
        <span>{{ group.label }}</span>
      </h3>
      <h3 v-else>{{ group.label }}</h3>
      <div :class="{ 'repository-links': group.repository }">
        <AssistantRecordResource
          v-for="resource in group.entries" :key="resource.ref"
          :resource="resource" v-bind="resourceProps"
          @open-resource="forwardResource" @inspect="$emit('inspect', $event)"
        />
      </div>
    </section>
  </article>
</template>

<script setup>
import { computed, reactive, useId } from 'vue'
import { ArrowUpRight, BookMarked, CalendarDays, ChevronDown } from '@lucide/vue'
import MarkdownPreview from '@/modules/workspace/ui/MarkdownPreview.vue'
import AssistantRecordText from './AssistantRecordText.vue'
import AssistantRecordResource from './AssistantRecordResource.vue'
import { workboardTime, groupWorkboardChanges, workboardDayLabel } from '../model/assistantWorkboard'
import { workboardChangeContent, workboardGithubLinks, workboardTextParts } from '../model/assistantGithub'
import { relatedResourceGroups, workboardStatusLabels } from '../model/assistantRecordResources'

const props = defineProps({
  item: { type: Object, required: true },
  timezone: { type: String, required: true },
  today: { type: String, required: true },
  line: { type: Number, default: undefined },
  owner: { type: String, default: '' },
  dueLabel: { type: String, default: '' }
})
const emit = defineEmits(['open-resource', 'inspect'])
const expanded = defineModel('expanded', { type: Boolean, default: false })
const headingId = useId()
const label = status => workboardStatusLabels[status] || '状态未知'
const resources = computed(() => props.item.resources || [])
const referencedResources = computed(() => [...resources.value, ...(props.item.timeline || []).flatMap(change => change.resources || [])])
const githubLinks = computed(() => workboardGithubLinks(referencedResources.value))
const resourceProps = computed(() => ({
  timezone: props.timezone,
  today: props.today,
  githubLinks: githubLinks.value
}))
const followupGroups = computed(() => {
  const followups = new Map()
  for (const resource of referencedResources.value) {
    if (resource.type !== 'wakeup') continue
    const prior = followups.get(resource.ref)
    if (!prior || prior.status === 'unavailable') followups.set(resource.ref, resource)
  }
  const entries = [...followups.values()]
  return [
    { kind: 'pending', entries: entries.filter(resource => resource.status === 'pending') },
    { kind: 'attention', entries: entries.filter(resource => ['unavailable', 'failed'].includes(resource.status)) },
    { kind: 'past', label: '过往安排', entries: entries.filter(resource => ['submitted', 'cancelled'].includes(resource.status)) }
  ].filter(group => group.entries.length)
})
const actionLabels = { approval: '前往原审批', answer: '前往对话答复' }
const pendingActions = computed(() => {
  const pending = new Map()
  for (const entry of referencedResources.value) {
    if (entry.type !== 'input' || entry.status !== 'requires_action' || !Object.hasOwn(actionLabels, entry.action_kind)) continue
    if (!/^\/(?:assistant\?|agent\/)/u.test(entry.url || '')) continue
    if (!new URLSearchParams(entry.url.split('?')[1]).get('turn_id')) continue
    if (!pending.has(entry.ref)) pending.set(entry.ref, entry)
  }
  return [...pending.values()]
})
const related = computed(() => relatedResourceGroups(props.item, githubLinks.value))
const openChanges = reactive(new Set())
const visibleTimeline = computed(() => {
  const groups = groupWorkboardChanges(props.item.timeline || [], props.timezone)
  let remaining = expanded.value ? Infinity : 3
  const visible = []
  for (const group of groups) {
    if (!remaining) break
    const entries = group.entries.slice(0, remaining).map(change => {
      const key = `task:${props.item.id}:${change.line}`
      const open = change.line === props.line || openChanges.has(key)
      return { ...change, key, open, ...workboardChangeContent(change, githubLinks.value, open) }
    })
    visible.push({ day: group.day, entries })
    remaining -= entries.length
  }
  return visible
})

function toggleChange(change) {
  if (change.open) openChanges.delete(change.key)
  else openChanges.add(change.key)
}

/** 在本地详情之间保留触发控件，返回后恢复焦点。 */
function forwardResource(resource, trigger) {
  emit('open-resource', resource, trigger)
}

</script>

<style scoped>
.record { min-width: 0; color: var(--color-text); font-size: 14px; }
.record-header { margin-bottom: 16px; }
.record-header h2 { margin: 0 0 8px; color: var(--color-text); font: inherit; font-size: 16px; line-height: 24px; overflow-wrap: anywhere; }
.record-meta { display: flex; flex-wrap: wrap; align-items: center; gap: 4px 12px; color: var(--color-text-secondary); font-size: 12px; }
.record-meta > span { display: inline-flex; align-items: center; gap: 4px; }
.record p { margin: 0; white-space: pre-wrap; overflow-wrap: anywhere; }
.record .record-description { margin-block: 12px; color: var(--color-text-secondary); line-height: 1.6; }
.record-plan { display: grid; justify-items: stretch; gap: 12px; margin-block-end: 16px; }
.record-next { padding: 12px 14px; background: var(--gray-25); border-radius: 8px; }
.record-next.needs-user { background: var(--main-40); }
.record-next.needs-user h3 { color: var(--main-700); }
.record-actions { display: flex; flex-wrap: wrap; gap: 8px; }
.record-actions a { display: inline-flex; align-items: center; gap: 8px; max-width: 100%; height: auto; min-height: 32px; padding-block: 4px; text-align: start; white-space: normal; overflow-wrap: anywhere; }
.record-actions a svg { flex: none; }
.record h3 { margin: 0 0 4px; font: inherit; }
.record-next h3 { color: var(--color-text-secondary); font-size: 13px; }
.record-next p, .record-progress p { line-height: 1.65; font-size: 14px; }
.record-markdown { margin-bottom: 16px; }
.record-section { margin-block: 20px; }
.record-section > h3 { margin-bottom: 8px; }
.repository-heading { display: flex; align-items: center; gap: 6px; }
.repository-heading span { min-width: 0; overflow-wrap: anywhere; }
.followup-group + .followup-group { margin-block-start: 6px; }
.followup-group summary {
  display: flex; align-items: center; gap: 4px; width: fit-content; min-height: 28px;
  color: var(--color-text-secondary); font-size: 12px; cursor: pointer; list-style: none;
}
.followup-group summary::-webkit-details-marker { display: none; }
.followup-group summary:hover { color: var(--color-text); }
.followup-group:not([open]) summary svg { transform: rotate(-90deg); }
.followup-group > .record-resource + .record-resource { border-block-start: 1px solid var(--border-surface); }
.followup-group > .record-resource { padding-block: 4px; }
.record-history { border-block-start: 1px solid var(--border-surface); padding-block-start: 14px; }
.history-day + .history-day { margin-block-start: 14px; }
.history-day h4 { margin: 0 0 8px; color: var(--gray-600); font: inherit; font-size: 12px; }
.history-entries { margin: 0; padding: 0; list-style: none; }
.history-entry {
  display: grid;
  grid-template-columns: 40px minmax(0, 1fr);
  gap: 16px;
  position: relative;
}
.history-entry:not(:last-child) { padding-block-end: 16px; }
.history-entry::before, .history-entry::after { content: ''; position: absolute; }
.history-entry:not(:last-child)::before { inset: 11px auto -11px 44px; width: 1px; background: var(--gray-200); }
.history-entry::after { top: 8px; left: 41px; width: 7px; height: 7px; border-radius: 50%; background: var(--gray-300); }
.history-day:first-of-type .history-entry:first-child::after, .history-entry.is-target::after { background: var(--main-color); }
.history-entry.is-target { border-radius: var(--radius-control); background: var(--color-primary-25); }
.history-entry time { color: var(--gray-600); font-size: 12px; line-height: 22px; font-variant-numeric: tabular-nums; }
.history-content { display: grid; gap: 4px; min-width: 0; font-size: 13px; line-height: 22px; }
.history-more {
  justify-self: start;
  padding: 0;
  border: 0;
  color: var(--main-700);
  background: none;
  font-size: 12px;
  cursor: pointer;
}
.history-more:hover { text-decoration: underline; }
.repository-links, .history-resources { display: flex; flex-wrap: wrap; gap: 6px; }
.record-history-toggle {
  display: flex;
  align-items: center;
  gap: 4px;
  padding: 4px 6px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--main-color);
  cursor: pointer;
  font-size: 13px;
}
.record-history-toggle:hover { background: var(--gray-50); }
.record-history-toggle[aria-expanded='true'] svg { transform: rotate(180deg); }
.record-status { border-radius: 4px; padding: 2px 8px; background: var(--gray-100); color: var(--color-text-secondary); font-size: 12px; }
.record-status:is([data-state='doing'], [data-state='scheduled']) { background: var(--color-primary-50); color: var(--color-primary-900); }
.record-status[data-state='done'] { background: var(--color-success-50); color: var(--color-success-700); }
.record-status[data-state='waiting'] { background: var(--color-warning-50); color: var(--color-warning-900); }
.record :is(button, a, summary):focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
</style>

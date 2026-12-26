<template>
  <section class="recent" aria-label="工作动态" :aria-busy="loading">
    <header>
      <a-input v-model:value="query" type="search" aria-label="搜索动态" placeholder="搜索动态" allow-clear>
        <template #prefix><Search :size="15" aria-hidden="true" /></template>
      </a-input>
      <Popover v-model:open="showFilters" trigger="click" placement="bottomRight" :arrow="false">
        <template #content>
          <div class="activity-filters" @keydown.esc.stop="dismissFilters">
            <label>时间
              <select v-model="period" aria-label="动态时间范围">
                <option value="all">全部时间</option>
                <option value="week">近 7 天</option>
                <option value="month">近 30 天</option>
                <option value="custom">自定义</option>
              </select>
            </label>
            <template v-if="period === 'custom'">
              <label>开始日期<input v-model="from" type="date" :max="to || undefined" /></label>
              <label>结束日期<input v-model="to" type="date" :min="from || undefined" /></label>
            </template>
          </div>
        </template>
        <button ref="filterButton" type="button" class="filter" :aria-expanded="showFilters" :class="{ applied: showFilters || period !== 'all' }" @keydown.esc.stop="dismissFilters"><ListFilter :size="16" aria-hidden="true" />筛选</button>
      </Popover>
      <button type="button" class="lucide-icon-btn" aria-label="刷新动态" :disabled="loading" @click="revision++"><RefreshCw :size="15" /></button>
    </header>
    <div v-if="data" class="activity-summary" aria-live="polite">
      <span>{{ data.activity?.length || 0 }} 条进展</span>
      <span>{{ periodLabel }}</span>
      <span v-if="query.trim()">匹配“{{ query.trim() }}”</span>
    </div>
    <p v-if="error" role="alert">{{ error }}</p>
    <p v-else-if="!data" role="status">正在读取动态…</p>
    <p v-else-if="from && to && from > to" role="alert">结束日期须在开始日期当天或之后</p>
    <p v-else-if="!groups.length" role="status">{{ data.activity?.length ? '没有匹配的动态' : '暂无工作动态' }}</p>
    <div v-else class="feed">
      <section v-for="group in groups" :key="group.day">
        <h3>{{ workboardDayLabel(group.day, today) }}</h3>
        <button
          v-for="change in group.entries" :key="change.kind + ':' + change.id + ':' + change.line"
          :data-change="[change.kind, change.id, change.line].join(':')"
          type="button" class="change" @click="$emit('open', change)"
        >
          <ListTodo :size="15" aria-label="事项" />
          <span class="change-title" :title="change.title">{{ change.title }}</span>
          <time :datetime="change.at">{{ workboardTime(change.at, timezone).slice(-5) }}</time>
          <span class="change-note" :title="change.text">{{ change.text }}</span>
        </button>
      </section>
    </div>
  </section>
</template>

<script setup>
import { computed, ref, shallowRef, watch } from 'vue'
import { ListFilter, ListTodo, RefreshCw, Search } from '@lucide/vue'
import { Popover } from 'ant-design-vue'
import { agentApi } from '@/apis/agent_api'
import { addDays, workboardTime, dayInTimezone, groupWorkboardChanges, workboardDayLabel } from '../model/assistantWorkboard'

const props = defineProps({ active: Boolean })
defineEmits(['open'])
const data = shallowRef(null)
const revision = ref(0)
const loading = ref(false)
const error = ref('')
const timezone = computed(() => data.value?.timezone || 'Asia/Shanghai')
const today = computed(() => dayInTimezone(Date.now(), timezone.value))
const query = ref('')
const showFilters = ref(false)
const filterButton = ref(null)
const period = ref('all')
const from = ref('')
const to = ref('')
const groups = computed(() => groupWorkboardChanges(data.value?.activity || [], timezone.value, {
  from: from.value, to: to.value, query: query.value
}))
const periodLabel = computed(() => ({ all: '全部时间', week: '近 7 天', month: '近 30 天', custom: '自定义' }[period.value]))

/** 键盘关闭筛选后把焦点还给工具栏。 */
function dismissFilters() {
  showFilters.value = false
  filterButton.value?.focus()
}

watch(period, value => {
  if (value === 'custom') return
  from.value = value === 'all' ? '' : addDays(today.value, value === 'week' ? -6 : -29)
  to.value = value === 'all' ? '' : today.value
})

watch([() => props.active, revision], async ([active], _, onCleanup) => {
  if (!active) return
  const controller = new AbortController()
  onCleanup(() => controller.abort())
  loading.value = true
  error.value = ''
  try {
    const result = await agentApi.getAssistantActivity(controller.signal)
    if (!controller.signal.aborted) data.value = result
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause.message || '无法读取动态'
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}, { immediate: true })
</script>

<style scoped>
.recent { display: flex; flex: 1; min-height: 220px; flex-direction: column; padding: 0 16px; }
header, h3, time, p { color: var(--color-text-secondary); font-size: 12px; }
header { display: flex; gap: 8px; align-items: center; padding: 14px 0 6px; }
button { border: 0; background: transparent; border-radius: var(--radius-control); cursor: pointer; color: inherit; }
button:not(:disabled):hover { background: var(--gray-100); }
button:not(:disabled):active { background: var(--gray-150); }
button:disabled { cursor: not-allowed; opacity: .6; }
@media (prefers-reduced-motion: no-preference) {
  button { transition: background-color .16s ease; }
}
button:focus-visible { outline: 2px solid var(--main-color); outline-offset: -2px; }
header :deep(.ant-input-affix-wrapper) { min-width: 0; flex: 1; height: 32px; }
header .filter { display: flex; align-items: center; flex: none; width: auto; gap: 8px; padding: 4px 8px; font-size: 13px; color: var(--color-text); }
.filter.applied { color: var(--main-700); background: var(--gray-50); }
.activity-filters { display: grid; gap: 10px; }
.activity-filters label { display: grid; grid-template-columns: 70px 150px; align-items: center; font-size: 13px; }
.activity-filters :is(input, select) { min-height: 32px; padding: 4px 8px; border-radius: var(--radius-control); border: 1px solid var(--border-surface); background: var(--gray-0); color: var(--color-text); }
header button { width: 32px; height: 32px; flex: none; display: grid; place-items: center; padding: 0; }
.feed { overflow-y: auto; margin: 0 -8px; padding: 8px 8px 20px; scrollbar-width: thin; }
.activity-summary { display: flex; flex-wrap: wrap; gap: 6px 12px; min-height: 24px; padding: 0 2px 7px; border-bottom: 1px solid var(--border-surface); color: var(--color-text-tertiary); font-size: 11px; }
.activity-summary span + span { position: relative; padding-inline-start: 12px; }
.activity-summary span + span::before { content: ''; position: absolute; inset-inline-start: 2px; top: 50%; width: 3px; height: 3px; border-radius: 50%; background: var(--gray-400); transform: translateY(-50%); }
.feed section + section { margin-top: 12px; }
h3 { margin: 4px 8px; font: inherit; font-size: 12px; }
p { text-align: center; margin: 24px 0; }
.change { display: grid; width: 100%; grid-template-columns: 16px minmax(0, 1fr) auto; align-items: center; gap: 2px 8px; text-align: left; padding: 8px; font-size: 13px; line-height: 1.6; }
.change svg { color: var(--color-text-secondary); }
.change-title { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; overflow-wrap: anywhere; font-size: 14px; line-height: 21px; }
.change-note { grid-column: 2 / -1; color: var(--color-text-secondary); white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
time { font-variant-numeric: tabular-nums; }
</style>

<template>
  <header class="mail-tools">
    <div class="tool-row">
      <div class="folders" role="group" aria-label="信件文件夹">
        <button v-for="(label, key) in folders" :key="key" type="button"
          :aria-pressed="folder === key" @click="folder = key">{{ label }}</button>
      </div>
      <button ref="searchButton" type="button" aria-label="搜索信件" title="搜索信件"
        :aria-expanded="searchOpen" @click="toggleSearch"><Search :size="16" /></button>
      <Popover v-model:open="showFilters" trigger="click" placement="bottomRight" :arrow="false">
        <template #content>
          <section class="mail-filters" aria-label="筛选收件" @keydown.esc.stop="dismissFilters">
            <header>
              <span>筛选{{ folders[folder] }}</span>
              <button type="button" :disabled="!applied.length" @click="clearFilters">重置</button>
              <button type="button" aria-label="关闭筛选" @click="dismissFilters"><X :size="16" /></button>
            </header>
            <div class="filter-fields">
              <template v-if="!sent">
                <span>来源</span>
                <Select aria-label="收件来源" :value="filters.source || undefined" placeholder="全部来源" allow-clear
                  :options="sources.map(item => ({ value: item.id, label: item.label }))"
                  @update:value="filters.source = $event || ''" />
              </template>
              <span>日期</span>
              <DatePicker :aria-label="sent ? '发件日期' : '收件日期'" :value="filters.day || null" value-format="YYYY-MM-DD"
                placeholder="不限日期" @update:value="filters.day = $event || ''" />
              <template v-if="!sent && (tasks.length || filters.task_id)">
                <span>关联事项</span>
                <Select aria-label="关联事项" :value="filters.task_id || undefined" placeholder="全部事项"
                  allow-clear show-search option-filter-prop="label" :options="tasks.map(task => ({ value: task.id, label: task.title }))"
                  @update:value="filters.task_id = $event || ''" />
              </template>
            </div>
            <div v-if="!sent" class="filter-options">
              <a-checkbox v-for="(label, key) in flags" :key="key" v-model:checked="filters[key]">{{ label }}</a-checkbox>
            </div>
            <details v-if="!sent && sources.length" class="coverage">
              <summary>收件来源与范围</summary>
              <p v-for="source in sources" :key="source.id">{{ source.label }} · {{ source.coverage }}</p>
            </details>
          </section>
        </template>
        <button ref="filterButton" type="button" aria-label="筛选" title="筛选"
          :aria-expanded="showFilters" :class="{ applied: applied.length }" @keydown.esc.stop="dismissFilters">
          <ListFilter :size="16" />
        </button>
      </Popover>
      <button type="button" :aria-label="'刷新' + folders[folder]" title="刷新列表" :disabled="loading" @click="emit('refresh')">
        <RefreshCw :size="15" />
      </button>
    </div>
    <a-input v-if="searchOpen" ref="search" v-model:value="filters.q" maxlength="200"
      :placeholder="sent ? '搜索标题、正文或收件人' : '搜索标题、正文或发件人'"
      aria-label="搜索信件内容" type="search" allow-clear @keydown.esc.stop.prevent="toggleSearch">
      <template #prefix><Search :size="15" aria-hidden="true" /></template>
    </a-input>
    <div v-if="applied.length" class="applied-filters">
      <button v-for="chip in applied" :key="chip.key" type="button" :aria-label="'移除筛选 ' + chip.label" @click="remove(chip.key)">
        <span>{{ chip.label }}</span><X :size="13" />
      </button>
      <button v-if="applied.length > 1" type="button" @click="clearFilters">清除筛选</button>
    </div>
  </header>
</template>

<script setup>
import { computed, nextTick, ref, watch } from 'vue'
import { ListFilter, RefreshCw, Search, X } from '@lucide/vue'
import { DatePicker, Popover, Select } from 'ant-design-vue'

const props = defineProps({
  loading: Boolean,
  sources: { type: Array, default: () => [] },
  tasks: { type: Array, default: () => [] }
})
const folder = defineModel('folder', { type: String, required: true })
const filters = defineModel('filters', { type: Object, required: true })
const emit = defineEmits(['refresh'])
const folders = { inbox: '收件', sent: '已发送' }
const flags = { followed: '我请助理关注的', failed: '处理失败' }
const sent = computed(() => folder.value === 'sent')
const showFilters = ref(false)
const filterButton = ref(null)
const searchOpen = ref(Boolean(filters.value.q))
const search = ref(null)
const searchButton = ref(null)
const applied = computed(() => {
  const { source, day, task_id } = filters.value
  const labels = {
    source: props.sources.find(item => item.id === source)?.label || '指定来源',
    day,
    task_id: props.tasks.find(item => item.id === task_id)?.title || '指定事项',
    ...flags
  }
  return Object.keys(labels).filter(key => filters.value[key]).map(key => ({ key, label: labels[key] }))
})

watch(folder, () => {
  showFilters.value = false
  searchOpen.value = Boolean(filters.value.q)
})

function toggleSearch() {
  searchOpen.value = !searchOpen.value
  if (!searchOpen.value) filters.value.q = ''
  nextTick(() => (searchOpen.value ? search : searchButton).value?.focus())
}

function dismissFilters() {
  showFilters.value = false
  filterButton.value?.focus()
}

function remove(key) {
  filters.value[key] = key in flags ? false : ''
}

function clearFilters() {
  applied.value.forEach(chip => remove(chip.key))
}
</script>

<style scoped>
.mail-tools { padding: 6px 14px; border-bottom: 1px solid var(--border-surface); }
.tool-row, .folders, .mail-filters header, .applied-filters { display: flex; align-items: center; gap: 3px; }
.folders { margin-right: auto; gap: 6px; }
button { display: inline-flex; justify-content: center; align-items: center; gap: 5px; min-width: 30px; height: 30px; padding: 0 6px; border: 0; border-radius: var(--radius-control); cursor: pointer; font: inherit; color: var(--color-text-secondary); background: transparent; }
button:hover:not(:disabled) { color: var(--color-text); background: var(--gray-50); }
button:active:not(:disabled) { background: var(--gray-100); }
button:focus-visible { outline: 2px solid var(--main-color); }
button:disabled { opacity: .5; cursor: default; }
.tool-row button:is([aria-pressed='true'], [aria-expanded='true'], .applied) { color: var(--main-700); background: var(--main-40); }
.folders button { padding: 0 10px; }
.mail-tools :deep(.ant-input-affix-wrapper) { height: 32px; margin: 6px 0 3px; }
.applied-filters { flex-wrap: wrap; gap: 6px; margin: 6px 0 3px; }
.applied-filters button { height: 26px; font-size: 12px; }
.applied-filters button:has(span) { background: var(--gray-50); color: var(--color-text); }
.applied-filters span { max-width: 172px; overflow: hidden; white-space: nowrap; text-overflow: ellipsis; }
.mail-filters { width: 280px; padding: 0 4px 4px; max-height: 70vh; overflow: auto; font-size: 13px; color: var(--color-text); }
.mail-filters header > span { margin-right: auto; font-size: 14px; }
.filter-fields { display: grid; grid-template-columns: 64px minmax(0, 1fr); align-items: center; gap: 8px; margin-block: 8px 12px; color: var(--color-text-secondary); }
.filter-fields > * { min-width: 0; }
.filter-options { display: grid; gap: 8px; padding-block: 12px; border-block-start: 1px solid var(--border-surface); }
.filter-options :deep(.ant-checkbox-wrapper) { margin: 0; font-size: 13px; }
.coverage { border-block-start: 1px solid var(--border-surface); padding-top: 12px; color: var(--color-text-secondary); font-size: 12px; line-height: 1.6; }
.coverage summary { cursor: pointer; }
.coverage p { margin: 6px 0; }
</style>

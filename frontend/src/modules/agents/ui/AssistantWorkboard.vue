<template>
  <div ref="surface" class="workboard" :inert="inspecting" @keydown.esc="onDetailEscape">
    <div class="workboard-inner" :class="{ 'has-detail': data && itemId }">
      <AgentListToolbar
        ref="toolbar"
        v-model:search="taskSearch"
        search-label="搜索事项"
        refresh-label="刷新工作台"
        :loading="loading"
        @refresh="load()"
      >
        <template #controls>
          <div v-if="layout !== 'compact'" class="view-toggle">
            <AgentManageFilters v-model="wideView" :options="taskViewOptions" aria-label="事项视图" />
          </div>
          <AgentManageFilters class="task-filters" v-model="taskScope" :options="taskFilters" aria-label="筛选事项" />
        </template>
      </AgentListToolbar>

      <a-alert v-if="error" class="workboard-alert" type="error" show-icon :message="error">
        <template #action><a-button type="link" size="small" @click="load()">重试</a-button></template>
      </a-alert>
      <details v-if="data?.errors?.length" class="workboard-errors">
        <summary>{{ data.partial ? '工作台资料读取不完整 · ' : '' }}{{ data.errors.length }} 条读取提示</summary>
        <ul>
          <li v-for="diagnostic in data.errors" :key="`${diagnostic.path}:${diagnostic.line}:${diagnostic.message}`">
            <code>{{ diagnostic.path }}{{ diagnostic.line ? `:${diagnostic.line}` : '' }}</code> · {{ diagnostic.message }}
            <AssistantSourceButton v-if="diagnostic.readable !== false && diagnostic.path?.endsWith('.md')" :path="diagnostic.path" @inspect="inspect" />
          </li>
        </ul>
      </details>
      <div class="task-layout">
        <div ref="taskRecords" class="task-records">
          <div v-if="loading && !data" class="task-loading" role="status" aria-label="正在加载事项">
            <div v-for="row in 4" :key="row" class="skeleton-row" aria-hidden="true"></div>
          </div>
          <section
            v-else-if="visibleTasks.length"
            :class="'task-' + layout"
            :aria-label="layout === 'board' ? '事项看板' : '事项列表'"
          >
            <div v-if="layout === 'table'" class="list-properties" aria-hidden="true">
              <span>事项</span>
              <span>下一步</span>
              <span>最近进展</span>
              <span>截止日期</span>
              <span class="list-meta-label">责任方</span>
              <span class="list-meta-label">关联</span>
            </div>
            <section v-for="group in taskGroups" :key="group.id" class="task-group" :data-column="group.id">
              <header class="column-heading">
                <h2 class="column-label" :data-state="group.id">
                  <component :is="statusIcons[group.id]" :size="15" aria-hidden="true" />{{ labels[group.id] }}
                </h2>
                <span class="column-count">{{ group.items.length }}</span>
              </header>
              <div class="task-entries">
                <button
                  v-for="item in group.items" :key="item.id"
                  type="button" class="task-entry"
                  :data-record="item.id"
                  :data-focus="`task:${item.id}`"
                  :aria-pressed="item.id === itemId"
                  @click="openDetail(item.id, { trigger: $event.currentTarget })"
                >
                  <span class="task-entry-heading" :title="item.title">{{ item.title }}</span>
                  <template v-if="layout === 'table'">
                    <span class="task-entry-note task-step" :title="group.open ? item.next : undefined">{{ group.open && item.next ? item.next : '—' }}</span>
                    <span class="task-progress">
                      <span class="task-entry-note" :title="item.progress">{{ item.progress || '—' }}</span>
                      <time v-if="item.progress_at" class="task-entry-updated" :datetime="item.progress_at" :title="workboardTime(item.progress_at, timezone)">{{ progressTime(item.progress_at) }}</time>
                    </span>
                  </template>
                  <span v-else-if="group.open && item.next" class="task-entry-note" :title="item.next">下一步 · {{ item.next }}</span>
                  <span v-else-if="item.progress || item.description" class="task-entry-note" :title="item.progress || item.description">{{ item.progress || item.description }}</span>
                  <span class="task-entry-properties">
                    <span v-if="item.due" class="task-entry-date" :data-urgency="dueUrgency(item)">
                      <CalendarDays v-if="layout !== 'table'" :size="13" aria-hidden="true" />
                      <time :datetime="item.due" :aria-label="dueLabel(item)" :title="dueLabel(item)">{{ shortDueDate(item.due) }}</time>
                      <span v-if="dueUrgency(item)">{{ dueUrgency(item) === 'late' ? '逾期' : '今天' }}</span>
                    </span>
                    <span v-else-if="layout === 'table'" class="task-entry-date">—</span>
                    <time v-else-if="layout === 'board' && item.progress_at && !(group.open && item.next)" :datetime="item.progress_at" :title="workboardTime(item.progress_at, timezone)">{{ progressTime(item.progress_at) }} 更新</time>
                    <span class="task-meta">
                      <span v-if="group.open && owners[item.owner] && (layout !== 'compact' || item.owner !== 'assistant')" class="task-entry-owner" :data-owner="item.owner">{{ owners[item.owner] }}</span>
                      <span v-if="item.resources?.length" class="task-entry-links" :title="`${item.resources.length} 条关联`" :aria-label="`${item.resources.length} 条关联`">
                        <Link2 :size="14" aria-hidden="true" />{{ item.resources.length }}
                      </span>
                    </span>
                  </span>
                </button>
              </div>
            </section>
          </section>
          <div v-else-if="data" class="workboard-empty" role="status">
            <ListTodo :size="24" aria-hidden="true" />
            <span>{{ taskEmptyText }}</span>
            <span v-if="taskSearch.trim()">调整搜索或筛选条件。</span>
            <button v-if="taskSearch.trim()" type="button" class="utility-action" @click="taskSearch = ''; toolbar?.focusSearch()">清除搜索</button>
          </div>
        </div>

        <section v-if="data && itemId" ref="detailBody" class="task-detail" role="region" :aria-label="detailTitle">
          <div class="detail-navigation">
            <button v-if="detailReturn" type="button" class="utility-action" @click="closeDetail">
              <ArrowLeft :size="15" aria-hidden="true" />{{ detailReturn }}
            </button>
            <p v-else-if="!selectedInView" class="detail-filter-note">当前筛选未显示此事项</p>
            <span v-else class="detail-label">{{ detailTitle }}</span>
            <template v-if="selectedItem">
              <button
                type="button" class="utility-action detail-discuss" @click="discuss"
                aria-label="在对话中跟进"
              >
                <MessageSquare :size="15" aria-hidden="true" />跟进
              </button>
              <AssistantSourceButton icon-only :path="selectedItem.path" @inspect="inspect" />
            </template>
            <button ref="closeButton" class="lucide-icon-btn detail-close" type="button" :title="`关闭${detailTitle}`" :aria-label="`关闭${detailTitle}`" @click="closeDetail">
              <X :size="17" aria-hidden="true" />
            </button>
          </div>
          <AssistantRecordDetail
            v-if="selectedItem" :item="selectedItem" :timezone="timezone" :today="today"
            :owner="detailOwner" :due-label="detailDue" :line="itemLine" v-model:expanded="timelineExpanded"
            @open-resource="openResource" @inspect="inspect"
          />
          <p v-else class="workboard-empty" role="status">{{ detailMessage }}</p>
        </section>
      </div>
    </div>
  </div>
</template>

<script setup>
import { computed, nextTick, onBeforeUnmount, reactive, ref, shallowRef, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import { useElementSize } from '@vueuse/core'
import { ArrowLeft, CalendarDays, Circle, CircleCheck, CircleX, Clock3, Columns3, Link2, List, ListTodo, MessageSquare, Play, X } from '@lucide/vue'
import { agentApi } from '@/apis/agent_api'
import AgentListToolbar from '@/modules/agents/ui/AgentListToolbar.vue'
import AgentManageFilters from '@/modules/agents/ui/AgentManageFilters.vue'
import AssistantRecordDetail from './AssistantRecordDetail.vue'
import AssistantSourceButton from './AssistantSourceButton.vue'
import { workboardStatusLabels as labels } from '../model/assistantRecordResources'
import { addDays, workboardTime, dayInTimezone } from '../model/assistantWorkboard'

const props = defineProps({
  inspecting: { type: Boolean, default: false },
  maximized: Boolean
})
const emit = defineEmits(['discuss', 'inspect'])
const router = useRouter()
const route = useRoute()
const data = shallowRef(null)
const error = ref('')
const loading = ref(false)
const taskScope = defineModel('taskScope', { type: String, default: 'all' })
const toolbar = ref(null)
const closeButton = ref(null)
const detailBody = ref(null)
const taskRecords = ref(null)
// 分栏详情也会挤占事项区域。以记录的实际宽度决定能否容纳三列看板。
const { width: recordsWidth } = useElementSize(taskRecords, undefined, { box: 'border-box' })
const wideView = ref()
watch(() => props.maximized, maximized => {
  wideView.value = maximized ? 'board' : 'table'
}, { immediate: true })
const layout = computed(() => recordsWidth.value < 720 ? 'compact' : wideView.value)
const taskSearch = defineModel('taskSearch', { type: String, default: '' })
const surface = ref(null)
const taskScroll = new Map()
const openDetails = new Map()
const expandedRecords = reactive(new Map())
let latestPosition = router.options.history.state.position
let pendingFocus
let inspectionOrigin
const detailHistory = computed(() => {
  const state = router.options.history.state
  return itemId.value && state.workboardPeek === detailKey.value ? state : null
})
const detailReturn = computed(() => ({ linked: '返回关联来源', activity: '返回动态', inbox: '返回收件箱', conversation: '返回对话' })[detailHistory.value?.workboardSource])
let workboardRequest

const statusIcons = { todo: Circle, doing: Play, waiting: Clock3, done: CircleCheck, cancelled: CircleX }
const openStates = ['todo', 'doing', 'waiting']
const closedStates = ['done', 'cancelled']
const owners = { assistant: '助理', user: '需要你', external: '等外部反馈' }
const timezone = computed(() => data.value?.timezone || 'Asia/Shanghai')
const today = computed(() => dayInTimezone(Date.now(), timezone.value))
const itemId = computed(() => typeof route.query.item === 'string' ? route.query.item : '')
const itemLine = computed(() => itemId.value && /^[1-9]\d*$/u.test(route.query.item_line || '') ? Number(route.query.item_line) : undefined)
const recordKey = computed(() => itemId.value && `task:${itemId.value}`)
const detailKey = computed(() => itemLine.value ? `${recordKey.value}:${itemLine.value}` : recordKey.value)
const detailTitle = '事项详情'
const tasks = computed(() => data.value?.tasks || [])
const tasksByScope = computed(() => {
  const open = tasks.value.filter(item => openStates.includes(item.status))
  return {
    all: tasks.value,
    open,
    user: open.filter(item => item.owner === 'user'),
    history: tasks.value.filter(item => closedStates.includes(item.status))
  }
})
const scopeLabels = { all: '全部', open: '待处理', user: '需要我', history: '已结束' }
const taskFilters = computed(() => Object.entries(scopeLabels).map(([value, label]) => ({
  value, label, count: data.value ? tasksByScope.value[value].length : '–'
})))
const taskViewOptions = [
  { value: 'board', label: '看板', icon: Columns3 },
  { value: 'table', label: '列表', icon: List }
]
const visibleTasks = computed(() => {
  const query = taskSearch.value.trim().toLowerCase()
  const entries = tasksByScope.value[taskScope.value]
  if (!query) return entries
  return entries.filter(item => [item.title, item.next, item.progress, item.description].some(value => value?.toLowerCase().includes(query)))
})
const taskGroups = computed(() => [...openStates, ...closedStates].map(id => {
  const open = openStates.includes(id)
  const items = visibleTasks.value.filter(item => item.status === id).sort(open ? byDueDate : byRecentUpdate)
  return { id, open, items }
}).filter(group => group.items.length))
const selectedItem = computed(() => tasks.value.find(task => task.id === itemId.value))
const detailOwner = computed(() => openStates.includes(selectedItem.value?.status) ? owners[selectedItem.value.owner] || '' : '')
const detailDue = computed(() => selectedItem.value?.due ? dueLabel(selectedItem.value) : '')
const detailMessage = computed(() => loading.value ? '正在读取详情…' : '找不到这条记录，请检查源文件或读取提示。')
const timelineExpanded = computed({
  get: () => expandedRecords.get(recordKey.value) ?? !!itemLine.value,
  set: value => { expandedRecords.set(recordKey.value, value) }
})
const selectedInView = computed(() => visibleTasks.value.some(item => item.id === itemId.value))
const taskEmptyText = computed(() => taskSearch.value.trim()
  ? '没有匹配的事项'
  : { all: '暂无事项', open: '暂无待处理事项', user: '暂时没有需要你处理的事项', history: '暂无已结束事项' }[taskScope.value])

void load()

watch(detailKey, async (key, previous) => {
  const position = router.options.history.state.position
  const origin = position < latestPosition ? openDetails.get(position) : null
  latestPosition = position
  pendingFocus = origin || (!key ? {} : null)
  await nextTick()
  if (origin && detailBody.value) detailBody.value.scrollTop = origin.detailTop
  else if (key && detailBody.value) detailBody.value.scrollTop = 0
  if (origin || !key) restoreFocus()
  else if (key !== previous) closeButton.value?.focus({ preventScroll: true })
})
watch([detailKey, data], revealSelection, { flush: 'post' })

/** 详情打开时定位选中项，关闭后布局可能还会变化，保持焦点所在的事项可见。 */
function revealSelection() {
  const selector = itemId.value ? '.task-entry[aria-pressed="true"]' : '.task-entry:focus'
  taskRecords.value?.querySelector(selector)?.scrollIntoView({ block: 'nearest' })
}

watch(() => props.inspecting, async open => {
  if (open) return
  await nextTick()
  if (inspectionOrigin?.isConnected) inspectionOrigin.focus({ preventScroll: true })
  inspectionOrigin = null
})
watch([itemLine, () => selectedItem.value?.timeline], async ([line, entries]) => {
  if (!line || !entries?.some(change => change.line === line)) return
  expandedRecords.set(recordKey.value, true)
  await nextTick()
  detailBody.value?.querySelector(`[data-timeline-line="${line}"]`)?.scrollIntoView({ block: 'nearest' })
})
onBeforeUnmount(() => workboardRequest?.abort())

/** 刷新取消上次读取，避免旧数据覆盖最新结果。 */
async function load() {
  workboardRequest?.abort()
  const controller = workboardRequest = new AbortController()
  loading.value = true
  error.value = ''
  try {
    const result = await agentApi.getAssistantWorkboard(controller.signal)
    if (!controller.signal.aborted) data.value = result
  } catch (cause) {
    if (!controller.signal.aborted) error.value = cause?.message || '无法读取工作台'
  } finally {
    if (!controller.signal.aborted) loading.value = false
  }
}

/** 同状态先排截止日，同日优先显示用户需要处理的事项。 */
function byDueDate(left, right) {
  return Number(!left.due) - Number(!right.due) ||
    (left.due || '').localeCompare(right.due || '') ||
    Number(right.owner === 'user') - Number(left.owner === 'user') ||
    byRecentUpdate(left, right) || left.id.localeCompare(right.id)
}

function byRecentUpdate(left, right) {
  return (right.updated_at || '').localeCompare(left.updated_at || '')
}

/** 打开关联事项时保留来源和滚动位置。 */
async function openDetail(id, { linked = false, trigger } = {}) {
  const key = `task:${id}`
  if (key === detailKey.value) return
  const switchRecord = !linked && !!itemId.value
  const position = router.options.history.state.position
  // 同一侧栏内换选记录时，关闭应回到最后点选的记录。
  if (!switchRecord || (detailHistory.value && openDetails.has(position - 1))) {
    latestPosition = position
    const element = trigger || document.activeElement
    openDetails.set(switchRecord ? position - 1 : position, {
      element,
      selector: focusSelector(element),
      detailTop: detailBody.value?.scrollTop || 0
    })
  }
  const source = linked ? 'linked' : null
  const target = {
    query: { ...route.query, item: id, item_line: undefined },
    state: { workboardPeek: !switchRecord || detailHistory.value ? key : null, workboardSource: source }
  }
  await (switchRecord ? router.replace(target) : router.push(target))
}

/** 用业务标识在重新渲染的事项、活动或来源上恢复焦点。 */
function focusSelector(element) {
  if (element?.dataset.focus) return `[data-focus="${CSS.escape(element.dataset.focus)}"]`
  if (element?.dataset.resource) {
    const change = element.closest('[data-timeline-line], [data-change]')
    const group = change?.dataset.change ? `[data-change="${CSS.escape(change.dataset.change)}"] ` :
      change?.dataset.timelineLine ? `[data-timeline-line="${change.dataset.timelineLine}"] ` : ''
    return `${group}[data-resource="${CSS.escape(element.dataset.resource)}"]`
  }
  return ''
}

/** 关闭详情后将焦点还给来源，视图切换后按标识找到同一条。 */
function restoreFocus() {
  if (!pendingFocus) return
  const { element, selector } = pendingFocus
  const target = (element?.isConnected && element) || (selector && (detailBody.value?.querySelector(selector) || surface.value?.querySelector(selector)))
  pendingFocus = null
  if (target) target.focus()
  else if (itemId.value) closeButton.value?.focus()
  else toolbar.value?.focusSearch()
}

async function closeDetail() {
  if (props.inspecting) return
  if (detailHistory.value) {
    router.back()
    return
  }
  await router.replace({ query: { ...route.query, item: undefined, item_line: undefined } })
}

/** 退出详情侧栏，工具栏内的 Esc 归搜索框自己处理。 */
function onDetailEscape(event) {
  if (props.inspecting || !itemId.value || event.defaultPrevented || event.target.closest('.list-toolbar')) return
  event.preventDefault()
  void closeDetail()
}

/** 卡片用短时间标明最近进展，完整日期留在悬停与详情里。 */
function progressTime(value) {
  const [date, time] = workboardTime(value, timezone.value).split(' ')
  if (date === today.value) return `今天 ${time}`
  if (date === addDays(today.value, -1)) return `昨天 ${time}`
  return `${shortDueDate(date)} ${time}`
}

/** 从预览内打开关联资源时，返回按钮还原当前详情。 */
function openResource(resource, trigger) {
  void openDetail(resource.ref.slice('task:'.length), { linked: true, trigger })
}

/** 原件预览由助理工作区承载，关闭后保留列表和详情。 */
function inspect(request) {
  inspectionOrigin = document.activeElement
  emit('inspect', request)
}

/** 在详情改变可用宽度前保存原视图位置，避免按重排后的卡片位置还原。 */
const scrollKey = computed(() => itemId.value ? `${layout.value}-detail` : layout.value)
watch(scrollKey, async (view, previous) => {
  if (taskRecords.value) taskScroll.set(previous, taskRecords.value.scrollTop)
  await nextTick()
  if (taskRecords.value) taskRecords.value.scrollTop = taskScroll.get(view) || 0
  revealSelection()
})

function shortDueDate(day) {
  const [year, monthText, dayText] = day.split('-')
  return `${today.value.startsWith(year) ? '' : `${year}年`}${Number(monthText)}月${Number(dayText)}日`
}

/** 结束时保留实际截止日期，紧急提示只用于未结事项。 */
function dueUrgency(item) {
  if (!item.due || !openStates.includes(item.status)) return ''
  if (item.due < today.value) return 'late'
  return item.due === today.value ? 'today' : ''
}

function dueLabel(item) {
  const date = shortDueDate(item.due)
  const urgency = dueUrgency(item)
  if (urgency === 'late') return `已逾期 · ${date}`
  if (urgency === 'today') return `今天到期 · ${date}`
  return openStates.includes(item.status) ? `${date}到期` : `原定 ${date}到期`
}

function discuss() {
  if (selectedItem.value) emit('discuss', selectedItem.value)
}
</script>

<style scoped>
.workboard {
  --assistant-workspace-row-height: 44px;
  --detail-width: clamp(340px, 34%, 500px);
  flex: 1;
  min-height: 0;
  min-width: 0;
  overflow: auto;
  color: var(--color-text);
  background: var(--bg-page);
  container: workboard / inline-size;
}
.workboard-inner {
  display: flex;
  flex-direction: column;
  height: 100%;
  padding: 0 var(--page-padding);
  /* 页面容器已提供两侧留白，工具栏只保留行内节奏。 */
  --toolbar-inline-padding: 0;
}
/* 布局切换和事项筛选使用不同的选中态。 */
.workboard :deep(.list-toolbar-controls) { margin-inline-start: 0; gap: 16px; }
.view-toggle { padding: 3px; border-radius: 8px; background: var(--gray-50); }
.view-toggle :deep(button) { min-height: 28px; padding-inline: 10px; }
.view-toggle :deep(button[aria-pressed='true']) { background: var(--bg-page); box-shadow: 0 0 0 1px var(--gray-200); }
.task-filters :deep(button[aria-pressed='true']) { background: var(--color-primary-50); color: var(--main-700); }
.task-filters :deep(button[aria-pressed='true'] span) { color: inherit; }
/* 事项没有新建按钮，搜索框展开时仍有空间切换筛选和视图。 */
@container workboard (width >= 480px) {
  .workboard :deep(.list-toolbar.is-searching .agent-manage-filters button[aria-pressed]) { display: inline-flex; }
}
.utility-action {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  min-height: 32px;
  padding: 5px 8px;
  border: 0;
  border-radius: var(--radius-control);
  color: var(--color-text-secondary);
  background: transparent;
  white-space: nowrap;
  cursor: pointer;
  font-size: 13px;
  transition:
    color 0.16s ease,
    background-color 0.16s ease;
}
.utility-action:hover { color: var(--color-text); background: var(--gray-50); }
.utility-action:active { background: var(--gray-150); }
.detail-discuss { flex: none; color: var(--main-700); }
.detail-close { flex: none; width: 32px; height: 32px; padding: 0; border: 0; border-radius: var(--radius-control); background: transparent; color: var(--color-text-secondary); cursor: pointer; }
.detail-close:hover { background: var(--gray-50); color: var(--color-text); }
.detail-close:disabled { opacity: .5; cursor: default; }
.workboard-alert, .workboard-errors { margin: 12px 0; }
.workboard-errors { max-height: 32%; overflow: auto; padding: 8px 12px; border: 1px solid var(--border-surface); border-radius: var(--radius-control); font-size: 13px; }
.workboard-errors summary { cursor: pointer; }
.workboard-errors ul { margin-bottom: 0; overflow-wrap: anywhere; }
.task-layout { display: grid; flex: 1; min-height: 0; min-width: 0; grid-template: minmax(0, 1fr) / minmax(0, 1fr); }
.has-detail .task-layout { grid-template-columns: minmax(0, 1fr) var(--detail-width); }
.task-layout > * { overflow: auto; }
.task-detail { min-width: 0; scroll-padding-block-start: 52px; padding: 0 8px 24px 20px; border-inline-start: 1px solid var(--border-surface); }
.has-detail .task-records { margin-inline-end: 16px; }
.detail-navigation {
  position: sticky;
  top: 0;
  z-index: 1;
  display: flex;
  align-items: center;
  gap: 4px;
  min-height: var(--assistant-workspace-row-height);
  margin-block-end: 16px;
  border-block-end: 1px solid var(--border-surface);
  background: var(--bg-page);
}
.detail-navigation > :first-child { margin-inline-end: auto; }
.detail-label, .detail-filter-note { margin-block: 0; color: var(--color-text-secondary); font-size: 13px; }
.task-records {
  container: task-records / inline-size;
  min-width: 0;
}
/* 列表工具栏只服务记录区，单独阅读详情时给正文让位。 */
@container workboard (width < 760px) {
  .workboard-inner { padding-inline: 12px; }
  .has-detail .task-layout { grid-template-columns: minmax(0, 1fr); }
  .has-detail .task-records, .has-detail .list-toolbar { display: none; }
  .task-detail { padding-inline: 4px; border: 0; }
  .detail-navigation { margin-block-end: 12px; }
  .task-filters { gap: 0; }
  .task-filters :deep(button) { padding-inline: 6px; }
  .workboard :deep(.list-toolbar-icon-button) { border-color: transparent; }
}
@container workboard (width < 360px) {
  .workboard-inner { padding-inline: 8px; }
  .task-filters :deep(button) { padding-inline: 4px; }
  .workboard :deep(.list-toolbar) { column-gap: 4px; }
}

.skeleton-row { display: grid; gap: 8px; padding: 14px 8px; }
.skeleton-row::before, .skeleton-row::after { content: ''; width: 45%; height: 12px; border-radius: 4px; background: var(--gray-100); }
.skeleton-row::after { width: 72%; height: 10px; }

.task-group { min-width: 0; }
.column-heading {
  display: flex;
  align-items: center;
  gap: 8px;
  min-height: 36px;
  padding-inline: 8px;
  color: var(--color-text-secondary);
}
.column-label { display: inline-flex; align-items: center; gap: 6px; margin: 0; color: inherit; font: inherit; font-size: 13px; }
.column-label[data-state='doing'] svg { color: var(--main-color); }
.column-label[data-state='waiting'] svg { color: var(--color-warning-700); }
.column-label[data-state='done'] svg { color: var(--color-success-700); }
.column-count { color: var(--color-text-tertiary); font-size: 12px; font-variant-numeric: tabular-nums; }
.task-entry {
  display: grid;
  grid-template-columns: minmax(0, 1fr);
  gap: 4px;
  align-content: start;
  min-width: 0;
  width: 100%;
  padding: 10px 8px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: inherit;
  font: inherit;
  text-align: start;
  cursor: pointer;
  scroll-margin-block: 48px 8px;
}
.task-entry:hover { background: var(--gray-50); }
.task-entry:active { background: var(--gray-100); }
.task-entry[aria-pressed='true'] { background: var(--main-40); box-shadow: inset 2px 0 var(--main-color); }
.task-entry-heading, .task-entry-note {
  display: -webkit-box;
  -webkit-line-clamp: 2;
  -webkit-box-orient: vertical;
  overflow: hidden;
  overflow-wrap: anywhere;
  font-size: 14px;
  line-height: 21px;
}
.task-entry-note { color: var(--color-text-secondary); font-size: 13px; line-height: 20px; }
.task-entry-properties, .task-entry-updated {
  color: var(--color-text-secondary);
  font-size: 12px;
  line-height: 18px;
  font-variant-numeric: tabular-nums;
}
.task-entry-properties, .task-meta { display: flex; align-items: center; flex-wrap: wrap; gap: 4px 12px; }
.task-entry-properties:has(> .task-meta:only-child:empty), .task-meta:empty { display: none; }
.task-entry-date, .task-entry-links { display: inline-flex; align-items: center; gap: 4px; white-space: nowrap; }
.task-entry-date[data-urgency='late'] { color: var(--color-error-700); }
.task-entry-date[data-urgency='today'] { color: var(--color-warning-900); }
.task-entry-owner[data-owner='user'] { color: var(--main-700); }

/* 窄栏里标题、摘要和可选属性按阅读顺序纵向排，不为缺失字段留空列。 */
.task-compact, .task-table { padding-block-end: 20px; }
.task-compact .task-group { padding-block-start: 6px; }
.task-compact .task-group + .task-group { margin-block-start: 6px; border-block-start: 1px solid var(--border-surface); }
.task-compact .task-entry { display: flex; flex-wrap: wrap; align-items: center; gap: 3px 10px; padding-block: 9px; }
.task-compact .task-entry-heading, .task-compact .task-entry-properties:has(.task-entry-date, .task-entry-owner) { width: 100%; }
.task-compact .task-entry-note { flex: 1; min-width: 0; -webkit-line-clamp: 1; }

/* 分组放不下五列时，已完成和已取消一起换行。只剩一组时卡片可铺满整行。 */
.task-board {
  display: grid;
  grid-template-columns: repeat(auto-fit, minmax(min(100%, 220px), 1fr));
  gap: 12px;
  align-items: start;
  padding-block: 14px 24px;
}
.task-board .task-group { background: var(--gray-25); border-radius: 10px; padding: 0 8px 8px; }
.task-board .column-heading {
  position: sticky;
  inset-block-start: 0;
  z-index: 1;
  padding-inline: 4px;
  min-height: 40px;
  background: var(--gray-25);
}
.task-board .task-entries { display: grid; gap: 8px; }
@container task-records (width < 1148px) {
  .task-board:has(> .task-group:nth-child(5)) { grid-template-columns: repeat(3, minmax(0, 1fr)); }
}
.task-board .task-group:only-child .task-entries { grid-template-columns: repeat(auto-fill, minmax(min(100%, 260px), 1fr)); }
.task-board .task-entry { gap: 6px; padding: 12px; background: var(--bg-page); border: 1px solid var(--border-surface); }
.task-board .task-entry:hover { border-color: var(--border-surface-hover); background: var(--gray-50); }
.task-board .task-entry[aria-pressed='true'] { border-color: var(--main-300); background: var(--main-40); box-shadow: none; }
.task-board .task-entry-properties { margin-block-start: 4px; }
.task-board .task-meta { display: contents; }
.task-board .task-entry-links { margin-inline-start: auto; }

.task-table { --task-list-columns: minmax(0, 1.25fr) minmax(0, 1fr) minmax(0, 1.15fr) 128px 72px 44px; }
.list-properties, .task-table .task-entry {
  display: grid;
  grid-template-columns: var(--task-list-columns);
  gap: 2px 16px;
  align-items: center;
  padding-inline: 12px;
}
.list-properties {
  position: sticky;
  inset-block-start: 0;
  z-index: 1;
  min-height: var(--assistant-workspace-row-height);
  background: var(--bg-page);
  color: var(--color-text-secondary);
  font-size: 12px;
}
.task-table .column-heading { min-height: 34px; padding-inline: 12px; border-radius: 6px; background: var(--gray-50); }
.task-table .task-group + .task-group { margin-block-start: 12px; }
.task-table .task-entry { min-height: 52px; align-content: center; border-block-end: 1px solid var(--border-surface); border-radius: 0; }
.task-table .task-entry:last-child { border-color: transparent; }
.task-table .task-entry-properties, .task-table .task-meta { display: contents; }
.task-table .task-entry-date { flex-wrap: wrap; gap: 0 6px; }
.task-table .task-entry-links { grid-column: 6; }
.task-table .task-entry-updated { display: block; color: var(--color-text-tertiary); }
.task-table .task-progress .task-entry-note { -webkit-line-clamp: 1; }
/* 适中宽度保留四个主要字段，责任方和关联数归到事项名下。 */
@container task-records (width < 1000px) {
  .task-table { --task-list-columns: minmax(0, 1.2fr) minmax(0, 1fr) minmax(0, 1.1fr) 120px; }
  .task-table .list-meta-label { display: none; }
  .task-table .task-entry { grid-template-areas: 'title next progress due' 'meta next progress due'; align-items: start; }
  .task-table .task-entry-heading { grid-area: title; }
  .task-table .task-step { grid-area: next; }
  .task-table .task-progress { grid-area: progress; }
  .task-table .task-entry-date { grid-area: due; }
  .task-table .task-meta { grid-area: meta; display: flex; }
}
.workboard-empty { display: grid; align-content: start; justify-items: center; gap: 8px; margin: 0; padding: 48px 12px; color: var(--color-text-secondary); text-align: center; }
.workboard-empty span + span { color: var(--color-text-tertiary); font-size: 12px; }
.workboard :is(button, a, summary):focus-visible { outline: 2px solid var(--main-color); outline-offset: 2px; }
.workboard .task-entry:focus-visible, .workboard .detail-close:focus-visible { outline-offset: -2px; }
@media (prefers-reduced-motion: no-preference) {
  .task-entry { transition: background-color .16s ease, border-color .16s ease; }
}
</style>

<script setup>
import { computed, onMounted, onUnmounted, ref, watch } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { CalendarClock, Clock3, Pause, Play, Plus, Save, Trash2, X, Zap } from '@lucide/vue'
import { onBeforeRouteLeave, useRoute, useRouter } from 'vue-router'

import { scheduledAgentApi } from '@/apis/scheduled_agent_api'
import ScheduledAgentEditor from '@/modules/agents/ui/ScheduledAgentEditor.vue'
import ScheduledAgentHistory from '@/modules/agents/ui/ScheduledAgentHistory.vue'
import {
  createRetriableRequestIds,
  isUnknownRequestResult,
  newScheduledAgentRequestId,
  scheduledAgentPatch
} from '@/modules/agents/ui/scheduledAgentRequests'
import AgentListToolbar from '@/modules/agents/ui/AgentListToolbar.vue'
import AgentManageFilters from '@/modules/agents/ui/AgentManageFilters.vue'
import AgentManageSplit from '@/modules/agents/ui/AgentManageSplit.vue'
import InfoCard from '@/shared/ui/InfoCard.vue'
import ExtensionCardGrid from '@/modules/extensions/ui/ExtensionCardGrid.vue'
import { useAgentStore } from '@/modules/agents/model/agent'
import {
  compareScheduledJobs,
  describeScheduledJob,
  scheduleStatus
} from '@/modules/agents/model/scheduleFrequency'

const router = useRouter()
const route = useRoute()
const missingLinkedJob = ref(false)
const agentStore = useAgentStore()
const jobs = ref([])
const historyRevision = ref(0)
const loading = ref(false)
const saving = ref(false)
const listError = ref('')
const editorError = ref('')
const saved = ref(false)
const uncertainFields = ref(new Set())
const taskEditor = ref(null)
const selectedJobId = ref('')
const removedJob = ref(null)
const creatingDraft = ref(false)
const pendingCreate = ref(null)
const activeActionId = ref('')
const searchQuery = ref('')
const toolbar = ref(null)
const statusFilter = ref('all')
const runNowRequests = createRetriableRequestIds()
let latestListRead = null
let discardConfirmOpen = false
const statusLabels = { active: '已开启', paused: '已暂停', ended: '已结束' }
// 只有运行中的任务用绿色，暂停用警告色，其余保持中性的信息等级。
const statusLevels = { active: 'success', paused: 'warning', ended: 'info' }
const stopReasons = {
  trigger_limit: '已达到最大执行次数',
  deadline: '截止时间内没有可执行的排期',
  schedule_consumed: '单次排期已领取'
}
const ACCEPTED_RUN_NOW_STATUSES = new Set([
  'dispatching',
  'submitted',
  'queued',
  'dispatched',
  'pending',
  'running'
])

const availableAgents = computed(() => (agentStore.agents || []).filter((agent) => agent.can_run))
const selectedJob = computed(() => jobs.value.find((job) => job.id === selectedJobId.value) || removedJob.value)
const detailOpen = computed(() => creatingDraft.value || Boolean(selectedJob.value))
const selectedStatus = computed(() =>
  selectedJob.value ? scheduleStatus(selectedJob.value) : null
)
const canPauseSelected = computed(() => selectedStatus.value === 'active' || (
  selectedStatus.value === 'ended' && selectedJob.value.schedule_enabled && selectedJob.value.pending_automatic_check
))
const dirty = computed(() => Boolean(taskEditor.value?.dirty))
const hasUnsavedChanges = computed(() => dirty.value || uncertainFields.value.size > 0 || Boolean(pendingCreate.value))
const actionBusy = computed(() => saving.value || Boolean(activeActionId.value))
const saveLabel = computed(() => {
  if (saving.value) return '正在保存'
  if (pendingCreate.value) return '创建结果待确认'
  if (editorError.value) return '保存失败'
  if (hasUnsavedChanges.value) return '未保存'
  return saved.value ? '已保存' : ''
})

const filteredJobs = computed(() => {
  const query = searchQuery.value.trim().toLocaleLowerCase()
  return jobs.value
    .filter((job) => {
      if (statusFilter.value !== 'all' && statusFilter.value !== scheduleStatus(job)) return false
      if (!query) return true
      return [job.name, job.prompt, agentLabel(job), describeScheduledJob(job)]
        .filter(Boolean)
        .some((value) => String(value).toLocaleLowerCase().includes(query))
    })
    .sort(compareScheduledJobs)
})

const filterOptions = computed(() => [
  { value: 'all', label: '全部', count: jobs.value.length },
  ...Object.entries(statusLabels).map(([value, label]) => ({
    value,
    label,
    count: jobs.value.filter((job) => scheduleStatus(job) === value).length
  }))
])

async function load({ silent = false, refreshHistory = true } = {}) {
  const read = Symbol()
  latestListRead = read
  if (!silent) loading.value = true
  listError.value = ''
  try {
    const result = await scheduledAgentApi.list()
    if (latestListRead !== read) return
    if (selectedJob.value && !result.jobs.some((job) => job.id === selectedJobId.value)) {
      // 服务端移除任务后，保留编辑器的最后一份基线和未保存草稿。
      if (hasUnsavedChanges.value || saving.value) removedJob.value = selectedJob.value
      else resetEditor()
    } else {
      removedJob.value = null
    }
    jobs.value = result.jobs
    if (refreshHistory) historyRevision.value += 1
  } catch (error) {
    if (latestListRead === read) listError.value = error.message || '加载计划任务失败'
  } finally {
    if (latestListRead === read) loading.value = false
  }
}

function agentLabel(job) {
  if (job.is_assistant) return job.agent_name || '助理'
  return availableAgents.value.find((agent) => agent.agent_id === job.agent_slug)?.name || job.agent_slug
}

/** 使用服务端回执更新列表和详情。 */
function showSavedJob(job) {
  if (job.deleted_at) {
    jobs.value = jobs.value.filter((item) => item.id !== job.id)
  } else if (jobs.value.some((item) => item.id === job.id)) {
    jobs.value = jobs.value.map((item) => item.id === job.id ? job : item)
  } else {
    jobs.value = [...jobs.value, job]
  }
}

/** 更换编辑对象时清理上一个任务的草稿状态。 */
function resetEditor(jobId = '', create = false) {
  selectedJobId.value = jobId
  removedJob.value = null
  creatingDraft.value = create
  pendingCreate.value = null
  uncertainFields.value.clear()
  editorError.value = ''
  saved.value = false
}

/** 显式创建使用固定请求，响应不明时原样重试。 */
async function createDraft(payload) {
  const resolvingEarlierAttempt = Boolean(pendingCreate.value)
  pendingCreate.value ??= { ...payload, request_id: newScheduledAgentRequestId() }
  try {
    const job = await scheduledAgentApi.create(pendingCreate.value)
    showSavedJob(job)
    resetEditor(job.deleted_at ? '' : job.id)
    saved.value = true
    void load({ silent: true, refreshHistory: false })
  } catch (error) {
    const expired = error.response?.data?.detail?.code === 'schedule_create_time_elapsed'
    if (expired || (!resolvingEarlierAttempt && !isUnknownRequestResult(error))) pendingCreate.value = null
    editorError.value = pendingCreate.value
      ? '创建结果待确认，请点击保存重试。'
      : error.message || '创建计划任务失败'
  }
}

/** 只提交这次草稿修改过的字段，保留其他入口对计划的更新。 */
async function saveChanges(jobId, { payload, baseline }) {
  const patch = scheduledAgentPatch(baseline, payload, uncertainFields.value)
  if (!Object.keys(patch).length) return
  try {
    const job = await scheduledAgentApi.update(jobId, patch)
    if (job.id !== jobId) throw new Error('保存响应的任务编号不匹配')
    if (selectedJobId.value !== jobId) return
    showSavedJob(job)
    taskEditor.value?.resetForm(job)
    uncertainFields.value.clear()
    saved.value = true
    void load({ silent: true })
  } catch (error) {
    if (selectedJobId.value !== jobId) return
    if (isUnknownRequestResult(error)) {
      for (const key of Object.keys(patch)) uncertainFields.value.add(key)
    }
    editorError.value = error.message || '保存计划任务失败'
  }
}

/** 创建和编辑均以点击保存为提交点。 */
async function saveEditor() {
  if (actionBusy.value || removedJob.value) return
  const jobId = selectedJobId.value
  const changes = pendingCreate.value ? null : await taskEditor.value?.validatedChanges()
  if ((!pendingCreate.value && !changes) || actionBusy.value || removedJob.value) return
  if (jobId !== selectedJobId.value || (!jobId && !creatingDraft.value)) return
  saving.value = true
  editorError.value = ''
  try {
    if (jobId) await saveChanges(jobId, changes)
    else await createDraft(changes?.payload)
  } finally {
    saving.value = false
  }
}

/** 放弃草稿需要确认，正在提交时等待回执。 */
async function canDismissEditor() {
  if (saving.value || discardConfirmOpen) return false
  if (!hasUnsavedChanges.value) return true
  discardConfirmOpen = true
  try {
    return await new Promise((resolve) => Modal.confirm({
      title: '离开任务编辑？',
      content: pendingCreate.value
        ? '创建结果待确认。离开后可以刷新列表查看任务。'
        : uncertainFields.value.size
          ? '上次保存结果待确认。离开会放弃当前草稿，保存结果以任务列表为准。'
          : '当前修改尚未保存。',
      okText: '放弃并离开',
      okType: 'danger',
      cancelText: '继续编辑',
      onOk: () => resolve(true),
      onCancel: () => resolve(false)
    }))
  } finally {
    discardConfirmOpen = false
  }
}

/** 选中另一项任务前保护草稿。 */
async function selectJob(job) {
  if (job.id === selectedJobId.value || !(await canDismissEditor())) return
  resetEditor(job.id)
}

/** 打开一个空白草稿。 */
async function openCreate() {
  if (creatingDraft.value || !(await canDismissEditor())) return
  resetEditor('', true)
}

/** 关闭详情前保护草稿。 */
async function closeDetail() {
  if (await canDismissEditor()) resetEditor()
}

/** 已保存任务的操作直接针对服务端计划。 */
async function runAction(job, action, fallback) {
  if (actionBusy.value || removedJob.value) return false
  activeActionId.value = job.id
  try {
    await action()
    await load({ silent: true })
    return true
  } catch (error) {
    message.error(error.message || fallback)
    return false
  } finally {
    activeActionId.value = ''
  }
}

/** 更新已保存配置的单项操作使用同一回执校验。 */
function updateSavedJob(job, patch, fallback) {
  return runAction(job, async () => {
    const savedJob = await scheduledAgentApi.update(job.id, patch)
    if (savedJob.id !== job.id) throw new Error('更新响应的任务编号不匹配')
    showSavedJob(savedJob)
  }, fallback)
}

function toggle(job) {
  return updateSavedJob(job, { enabled: !canPauseSelected.value }, '更新任务状态失败')
}

/** 确认服务端当前的脚本版本，不提交其他草稿字段。 */
function saveCheckScript(job) {
  if (taskEditor.value?.checkScriptPath !== job.check_script_path) return
  return updateSavedJob(job, { check_script_path: job.check_script_path }, '重新保存脚本失败')
}

async function runNow(job) {
  if (actionBusy.value) return
  if (hasUnsavedChanges.value) message.info('立即运行使用已保存的任务配置')
  activeActionId.value = job.id
  const requestId = runNowRequests.get(job.id)
  try {
    const run = await scheduledAgentApi.runNow(job.id, requestId)
    if (!run?.id || typeof run.status !== 'string') throw new Error('运行结果待确认，请重试')
    runNowRequests.complete(job.id)
    await load({ silent: true })
    if (run.status === 'checking') {
      message.info('已提交脚本检查')
    } else if (ACCEPTED_RUN_NOW_STATUSES.has(run.status)) {
      message.success('已创建一次立即运行')
    } else if (run.status === 'completed') {
      message.success('本次运行已完成')
    } else if (run.status === 'cancelled' || run.status === 'cancelling') {
      message.info(run.status === 'cancelled' ? '本次运行已取消' : '本次运行正在取消')
    } else if (run.status === 'waiting') {
      message.info('本次运行正在等待处理')
    } else if (run.status === 'skipped') {
      message.warning(run.error_message || '本次运行已跳过')
    } else {
      message.error(run.error_message || `立即运行状态：${run.status || '未知'}`)
    }
  } catch (error) {
    if (!isUnknownRequestResult(error)) runNowRequests.complete(job.id)
    message.error(error.message || '立即运行失败')
  } finally {
    activeActionId.value = ''
  }
}

function remove(job) {
  Modal.confirm({
    title: '删除计划任务？',
    content: hasUnsavedChanges.value
      ? '删除会停止未来触发，并放弃尚未保存的修改。历史运行记录会保留。'
      : '删除会停止未来触发。历史运行记录会保留。',
    okText: '删除',
    cancelText: '取消',
    okType: 'danger',
    async onOk() {
      const removed = await runAction(
        job,
        () => scheduledAgentApi.remove(job.id),
        '删除计划任务失败'
      )
      if (removed && selectedJobId.value === job.id) resetEditor()
    }
  })
}

async function openSession(run) {
  if (!run.session_available || !run.thread_id) return
  await router.push({ name: 'AgentCompWithThreadId', params: { thread_id: run.thread_id } })
}

watch([searchQuery, statusFilter], () => {
  if (!selectedJob.value || saving.value || hasUnsavedChanges.value) return
  if (!filteredJobs.value.some((job) => job.id === selectedJobId.value)) resetEditor()
})

/** 保护刷新和关闭标签页时还留在编辑器内的草稿。 */
function warnBeforeUnload(event) {
  if (!saving.value && !hasUnsavedChanges.value) return
  event.preventDefault()
  event.returnValue = ''
}

/** 事项可直接定位到关联计划，切换目标前仍检查未保存的草稿。 */
async function openLinkedJob() {
  const id = route.query.schedule_id
  missingLinkedJob.value = false
  if (typeof id !== 'string' || !id || listError.value) return
  const job = jobs.value.find((item) => item.id === id)
  if (!job) {
    missingLinkedJob.value = true
    return
  }
  await selectJob(job)
  if (selectedJobId.value === id) {
    searchQuery.value = ''
    statusFilter.value = 'all'
  }
}

watch(() => route.query.schedule_id, openLinkedJob)
defineExpose({ beforeLeave: canDismissEditor })

onMounted(async () => {
  window.addEventListener('beforeunload', warnBeforeUnload)
  if (!agentStore.isInitialized) await agentStore.initialize()
  await load()
  await openLinkedJob()
})

onUnmounted(() => window.removeEventListener('beforeunload', warnBeforeUnload))
onBeforeRouteLeave(canDismissEditor)
</script>

<template>
  <div class="scheduled-view">
    <AgentManageSplit
      list-label="计划任务列表"
      :expanded="detailOpen"
    >
      <AgentListToolbar
        ref="toolbar"
        v-model:search="searchQuery"
        search-label="搜索已安排任务"
        refresh-label="刷新计划任务"
        :loading="loading"
        :compact-search="detailOpen"
        @refresh="load()"
      >
        <template #controls>
          <AgentManageFilters
            v-model="statusFilter"
            :options="filterOptions"
            aria-label="任务状态筛选"
          />
        </template>
        <template #actions>
          <a-button :type="detailOpen ? 'default' : 'primary'" @click="openCreate">
            <template #icon><Plus :size="14" aria-hidden="true" /></template>
            新建任务
          </a-button>
        </template>
      </AgentListToolbar>

      <a-alert v-if="listError" class="list-alert" type="error" show-icon :message="listError">
        <template #action><a-button size="small" @click="load()">重新加载</a-button></template>
      </a-alert>

      <template v-else>
        <a-alert v-if="missingLinkedJob" class="linked-job-alert" type="warning" show-icon closable message="关联的计划任务不可访问或已删除" />

        <div v-if="loading" role="status" aria-label="正在加载计划任务">
          <div v-if="detailOpen" class="task-list">
            <span v-for="index in 3" :key="index" class="task-skeleton-row"></span>
          </div>
          <ExtensionCardGrid v-else :min-width="320">
            <span v-for="index in 3" :key="index" class="task-skeleton-card"></span>
          </ExtensionCardGrid>
        </div>

        <ExtensionCardGrid v-else-if="!detailOpen && filteredJobs.length" :min-width="320">
          <InfoCard
            v-for="job in filteredJobs"
            :key="job.id"
            :title="job.name"
            :description="job.prompt"
            :default-icon="CalendarClock"
            :status="{
              label: statusLabels[scheduleStatus(job)],
              level: statusLevels[scheduleStatus(job)],
              showDot: false
            }"
            class="task-card"
            @click="selectJob(job)"
          >
            <template #tags>
              <span class="task-card-schedule">
                <Clock3 :size="14" aria-hidden="true" />
                <span :title="describeScheduledJob(job)">{{ describeScheduledJob(job) }}</span>
              </span>
              <time
                v-if="scheduleStatus(job) === 'active' && job.next_run_at"
                class="task-card-next-run"
                :datetime="job.next_run_at_local || job.next_run_at"
                :title="job.next_run_at_local ? job.timezone : 'UTC'"
              >
                {{ job.check_script_path ? '下次检查' : '下次执行' }}
                {{ (job.next_run_at_local || job.next_run_at).slice(0, 16).replace('T', ' ')
                }}{{ job.next_run_at_local ? '' : ' UTC' }}
              </time>
            </template>
          </InfoCard>
        </ExtensionCardGrid>

        <div v-else-if="filteredJobs.length" class="task-list">
          <button
            v-for="job in filteredJobs"
            :key="job.id"
            type="button"
            class="task-row manage-split-row"
            :aria-current="selectedJobId === job.id ? 'true' : undefined"
            @click="selectJob(job)"
          >
            <span class="task-copy">
              <strong>{{ job.name }}</strong>
              <small>{{ describeScheduledJob(job) }}</small>
            </span>
            <span class="task-state">{{ statusLabels[scheduleStatus(job)] }}</span>
          </button>
        </div>

        <div v-else class="list-empty">
          <CalendarClock :size="24" aria-hidden="true" />
          <strong>{{ jobs.length ? '没有匹配的任务' : '还没有计划任务' }}</strong>
          <span>{{ jobs.length ? '调整搜索或筛选条件。' : '使用上方的“新建任务”开始。' }}</span>
          <button v-if="searchQuery.trim()" type="button" class="empty-action" @click="searchQuery = ''; toolbar?.focusSearch()">清除搜索</button>
        </div>
      </template>
      <template #detail>
        <Transition name="detail-slide">
          <section
            v-if="detailOpen"
            class="detail-pane manage-split-detail"
            aria-label="计划任务详情"
          >
            <header class="detail-toolbar">
              <div class="detail-status">
                <span class="task-status" :class="{ inactive: removedJob || selectedStatus !== 'active' }">
                  {{ removedJob ? '已删除' : selectedJob ? statusLabels[selectedStatus] : '新任务' }}
                </span>
                <span v-if="!removedJob && stopReasons[selectedJob?.stop_reason]" class="save-state">
                  {{ stopReasons[selectedJob.stop_reason] }}
                </span>
                <span v-if="saveLabel" class="save-state" :class="{ saved: saved && !hasUnsavedChanges && !saving, error: editorError }" role="status">{{ saveLabel }}</span>
              </div>
              <div class="detail-actions">
                <template v-if="selectedJob && !removedJob">
                  <button
                    type="button"
                    :disabled="actionBusy || (selectedJob.stop_reason === 'trigger_limit' && !runNowRequests.has(selectedJob.id))"
                    title="使用已保存的任务配置"
                    @click="runNow(selectedJob)"
                  >
                    <Zap :size="14" aria-hidden="true" />
                    立即运行
                  </button>
                  <button
                    v-if="selectedStatus !== 'ended' || canPauseSelected"
                    type="button"
                    :disabled="actionBusy"
                    @click="toggle(selectedJob)"
                  >
                    <Pause v-if="canPauseSelected" :size="14" aria-hidden="true" />
                    <Play v-else :size="14" aria-hidden="true" />
                    {{ canPauseSelected ? '暂停' : '恢复' }}
                  </button>
                  <button
                    type="button"
                    class="icon-button danger"
                    aria-label="删除任务"
                    :disabled="actionBusy"
                    @click="remove(selectedJob)"
                  >
                    <Trash2 :size="14" aria-hidden="true" />
                  </button>
                </template>
                <button
                  type="button"
                  class="save-button"
                  :disabled="actionBusy || Boolean(removedJob) || (!creatingDraft && !hasUnsavedChanges)"
                  @click="saveEditor"
                >
                  <Save :size="14" aria-hidden="true" />
                  保存
                </button>
                <button
                  type="button"
                  class="icon-button"
                  aria-label="关闭任务详情"
                  :disabled="saving"
                  @click="closeDetail"
                >
                  <X :size="17" aria-hidden="true" />
                </button>
              </div>
            </header>

            <p v-if="creatingDraft && editorError" class="draft-error" role="alert">{{ editorError }}</p>
            <ScheduledAgentEditor
              :key="selectedJob?.id ?? 'new-task'"
              ref="taskEditor"
              :job="selectedJob"
              :agents="availableAgents"
              :saving="saving"
              :action-busy="actionBusy || Boolean(removedJob)"
              :has-unconfirmed-fields="uncertainFields.size > 0"
              :error="creatingDraft ? '' : editorError"
              :inert="saving || Boolean(pendingCreate)"
              @save-script="saveCheckScript(selectedJob)"
            />

            <ScheduledAgentHistory
              v-if="selectedJob && !removedJob"
              :job-id="selectedJob.id"
              :revision="historyRevision"
              @open-session="openSession"
            />
          </section>
        </Transition>
      </template>
    </AgentManageSplit>
  </div>
</template>

<style lang="less" scoped>
.scheduled-view {
  display: flex;
  width: 100%;
  flex: 1;
  min-height: 0;
  overflow: hidden;
  flex-direction: column;
}

.list-alert {
  flex: 1;
  margin: 20px;
}

.linked-job-alert {
  margin: 12px;
}

.task-card-schedule,
.task-card-next-run {
  color: var(--color-text-secondary);
  font-size: 12px;
  font-variant-numeric: tabular-nums;
}

.task-card-schedule {
  display: flex;
  align-items: center;
  min-width: 0;
  gap: 6px;

  span {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }
}

.task-list {
  display: grid;
  /* 行盒与工具栏首个 chip 对齐，行内文字与 chip 文字对齐，右侧收在工具栏内容边。 */
  padding: 8px var(--page-padding) 8px 10px;
  gap: 4px;
}

.task-list .task-row.manage-split-row {
  padding-inline: 7px;
}

.task-copy {
  display: grid;
  min-width: 0;
  gap: 3px;

  strong,
  small {
    overflow: hidden;
    text-overflow: ellipsis;
    white-space: nowrap;
  }

  strong {
    color: var(--gray-900);
    font-size: 13px;
    font-weight: 500;
  }

  small {
    color: var(--color-text-secondary);
    font-size: 12px;
    font-variant-numeric: tabular-nums;
  }
}

.task-state {
  color: var(--color-text-secondary);
  font-size: 12px;
}

.task-skeleton-row,
.task-skeleton-card {
  border-radius: 8px;
  background: var(--gray-25);
}

.task-skeleton-row {
  height: 62px;
}

.task-skeleton-card {
  height: 148px;
}

.list-empty {
  display: grid;
  align-content: start;
  justify-items: center;
  gap: 8px;
  margin: 0;
  padding: 48px 12px;
  color: var(--color-text-secondary);
  text-align: center;

  strong {
    color: var(--color-text);
  }

  span {
    color: var(--color-text-tertiary);
    font-size: 12px;
  }
}

.empty-action {
  display: inline-flex;
  align-items: center;
  min-height: 32px;
  padding: 5px 8px;
  border: 0;
  border-radius: var(--radius-control);
  background: transparent;
  color: var(--color-text-secondary);
  font: inherit;
  font-size: 13px;
  cursor: pointer;

  &:hover {
    background: var(--gray-50);
    color: var(--color-text);
  }

  &:active {
    background: var(--gray-150);
  }
}

.detail-pane {
  --plan-content-width: 820px;
  --plan-content-padding: 22px;
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
  /* 与列表工具栏同底色，粘性页头滚动时不出现色带。 */
  background: var(--bg-page);
}

.detail-toolbar {
  position: sticky;
  z-index: 2;
  top: 0;
  display: flex;
  /* 与列表工具栏同高同底色，两侧内缩跟随正文的居中宽度。 */
  min-height: 49px;
  padding: 0 max(var(--plan-content-padding), calc((100% - var(--plan-content-width)) / 2 + var(--plan-content-padding)));
  background: var(--bg-page);
  border-bottom: 1px solid var(--border-surface);
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.detail-status {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 4px 10px;
}

.save-state {
  color: var(--gray-600);
  font-size: 12px;

  &.saved {
    color: var(--color-success-700);
  }

  &.error {
    color: var(--color-error-700);
  }
}

.draft-error {
  width: min(100%, 820px);
  margin: 8px auto 0;
  padding-inline: 22px;
  color: var(--color-error-700);
  font-size: 12px;
}

.task-status {
  color: var(--color-success-700);
  font-size: 12px;

  &.inactive {
    color: var(--color-text-secondary);
  }
}

.detail-actions {
  display: flex;
  align-items: center;
  gap: 4px;

  button {
    display: inline-flex;
    height: 32px;
    padding: 0 8px;
    border: 1px solid transparent;
    border-radius: var(--radius-control);
    background: transparent;
    color: var(--color-text-secondary);
    font: inherit;
    font-size: 13px;
    cursor: pointer;
    align-items: center;
    justify-content: center;
    gap: 4px;

    svg {
      flex: none;
    }

    &:hover:not(:disabled) {
      background: var(--gray-50);
      color: var(--color-text);
    }

    &:focus-visible {
      outline: 2px solid var(--main-color);
      outline-offset: 1px;
    }

    &:disabled {
      cursor: default;
      opacity: 0.45;
    }
  }

  .icon-button {
    width: 32px;
    padding: 0;
  }

  .danger:hover:not(:disabled) {
    background: var(--color-error-50);
    color: var(--color-error-700);
  }
}

.detail-slide-enter-active {
  transition:
    flex-basis 160ms cubic-bezier(0.16, 1, 0.3, 1),
    width 160ms cubic-bezier(0.16, 1, 0.3, 1),
    opacity 130ms ease,
    transform 160ms cubic-bezier(0.16, 1, 0.3, 1);
  overflow: hidden;
  min-width: 0 !important;
}

.detail-slide-leave-active {
  transition:
    flex-basis 140ms cubic-bezier(0.16, 1, 0.3, 1),
    width 140ms cubic-bezier(0.16, 1, 0.3, 1),
    opacity 110ms ease,
    transform 140ms cubic-bezier(0.16, 1, 0.3, 1);
  overflow: hidden;
  min-width: 0 !important;
}

.detail-slide-enter-from,
.detail-slide-leave-to {
  flex-basis: 0 !important;
  width: 0 !important;
  min-width: 0 !important;
  opacity: 0;
  transform: translateX(14px);
}

@media (max-width: 640px) {
  :deep(.manage-split.has-detail) {
    display: block;

    .manage-split-list {
      display: none;
    }

    .manage-split-detail {
      width: 100%;
      height: 100%;
    }
  }

  .detail-toolbar {
    padding-inline: 12px;
  }

  .detail-actions button:not(.icon-button):not(.save-button) {
    width: 32px;
    padding: 0;
    font-size: 0;
    gap: 0;
  }
}

@media (prefers-reduced-motion: reduce) {
  .detail-slide-enter-active,
  .detail-slide-leave-active {
    transition: none;
  }

  .detail-slide-enter-from,
  .detail-slide-leave-to {
    transform: none;
  }
}
</style>

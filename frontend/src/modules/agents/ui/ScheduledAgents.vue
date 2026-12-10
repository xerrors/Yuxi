<script setup>
import { computed, onMounted, ref, watch } from 'vue'
import { message, Modal } from 'ant-design-vue'
import { CalendarClock, Clock3, Pause, Play, Trash2, X, Zap } from '@lucide/vue'
import { onBeforeRouteLeave, useRouter } from 'vue-router'

import { scheduledAgentApi } from '@/apis/scheduled_agent_api'
import ScheduledAgentEditor from '@/modules/agents/ui/ScheduledAgentEditor.vue'
import ScheduledAgentHistory from '@/modules/agents/ui/ScheduledAgentHistory.vue'
import {
  createRetriableRequestIds,
  createScheduledAgentAutosave
} from '@/modules/agents/ui/scheduledAgentAutosave'
import AgentManageFilters from '@/modules/agents/ui/AgentManageFilters.vue'
import AgentManageHeader from '@/modules/agents/ui/AgentManageHeader.vue'
import AgentManageSplit from '@/modules/agents/ui/AgentManageSplit.vue'
import InfoCard from '@/shared/ui/InfoCard.vue'
import ExtensionCardGrid from '@/modules/extensions/ui/ExtensionCardGrid.vue'
import { useAgentStore } from '@/modules/agents/model/agent'
import { compareScheduledJobs, describeScheduledJob, scheduleStatus } from '@/modules/agents/model/scheduleFrequency'

const router = useRouter()
const agentStore = useAgentStore()
defineProps({
  title: { type: String, default: '' }
})
const jobs = ref([])
const historyRevision = ref(0)
const loading = ref(false)
const saving = ref(false)
const listError = ref('')
const editorError = ref('')
const saveState = ref('idle')
const selectedJobId = ref('')
const creatingDraft = ref(false)
const activeActionId = ref('')
const searchQuery = ref('')
const statusFilter = ref('all')
const runNowRequests = createRetriableRequestIds()
const statusLabels = { active: '已开启', paused: '已暂停', ended: '已结束' }
const ACCEPTED_RUN_NOW_STATUSES = new Set([
  'dispatching',
  'submitted',
  'queued',
  'dispatched',
  'pending',
  'running'
])

const availableAgents = computed(() => (agentStore.agents || []).filter((agent) => agent.can_run))
const selectedJob = computed(() => jobs.value.find((job) => job.id === selectedJobId.value) || null)
const detailOpen = computed(() => creatingDraft.value || Boolean(selectedJob.value))
const selectedStatus = computed(() =>
  selectedJob.value ? scheduleStatus(selectedJob.value) : null
)

const filteredJobs = computed(() => {
  const query = searchQuery.value.trim().toLocaleLowerCase()
  return jobs.value.filter((job) => {
    if (statusFilter.value !== 'all' && statusFilter.value !== scheduleStatus(job)) return false
    if (!query) return true
    return [job.name, job.prompt, agentLabel(job), describeScheduledJob(job)]
      .filter(Boolean)
      .some((value) => String(value).toLocaleLowerCase().includes(query))
  }).sort(compareScheduledJobs)
})

const filterOptions = computed(() => [
  { value: 'all', label: '全部', count: jobs.value.length },
  ...Object.entries(statusLabels).map(([value, label]) => ({
    value,
    label,
    count: jobs.value.filter((job) => scheduleStatus(job) === value).length
  }))
])

async function load({ silent = false } = {}) {
  if (!silent) loading.value = true
  listError.value = ''
  try {
    jobs.value = (await scheduledAgentApi.list()).jobs || []
    historyRevision.value += 1
    if (selectedJobId.value && !jobs.value.some((job) => job.id === selectedJobId.value)) {
      selectedJobId.value = ''
    }
  } catch (error) {
    listError.value = error.message || '加载定时任务失败'
  } finally {
    if (!silent) loading.value = false
  }
}

function agentLabel(job) {
  return (
    availableAgents.value.find((agent) => agent.agent_id === job.agent_slug)?.name || job.agent_slug
  )
}

const autosave = createScheduledAgentAutosave({
  persist: ({ jobId, payload, requestId }) =>
    jobId
      ? scheduledAgentApi.update(jobId, payload)
      : scheduledAgentApi.create({ ...payload, request_id: requestId }),
  onPersisted(savedJob, { created, finalizeDraft }) {
    if (created) jobs.value = [savedJob, ...jobs.value]
    else {
      jobs.value = jobs.value.map((job) => (job.id === savedJob.id ? savedJob : job))
    }
    if (finalizeDraft) {
      creatingDraft.value = false
      selectedJobId.value = savedJob.id
    }
  },
  onState(next) {
    saveState.value = next.state
    saving.value = next.saving
    editorError.value = next.error
  }
})

function flushAutoSave() {
  return autosave.flush()
}

function queueAutoSave(change) {
  autosave.queue(change, selectedJob.value?.id)
}

async function selectJob(job) {
  if (!(await flushAutoSave()) || job.id === selectedJobId.value) return
  creatingDraft.value = false
  selectedJobId.value = job.id
  autosave.leaveEditor()
}

async function openCreate() {
  if (!(await flushAutoSave())) return
  autosave.beginDraft()
  creatingDraft.value = true
  selectedJobId.value = ''
}

async function closeDetail() {
  const discardingInvalidDraft = creatingDraft.value && autosave.canDiscardInvalidDraft()
  if (!discardingInvalidDraft && !(await flushAutoSave())) return
  creatingDraft.value = false
  selectedJobId.value = ''
  autosave.leaveEditor()
}

async function runAction(job, action, fallback) {
  if (!(await flushAutoSave())) return null
  activeActionId.value = job.id
  try {
    const result = await action()
    await load({ silent: true })
    return result
  } catch (error) {
    message.error(error.message || fallback)
    return null
  } finally {
    activeActionId.value = ''
  }
}

function toggle(job) {
  return runAction(
    job,
    () => scheduledAgentApi.update(job.id, { enabled: !job.enabled }),
    '更新任务状态失败'
  )
}

async function runNow(job) {
  if (!(await flushAutoSave())) return
  activeActionId.value = job.id
  const requestId = runNowRequests.get(job.id)
  try {
    const run = await scheduledAgentApi.runNow(job.id, requestId)
    runNowRequests.complete(job.id)
    await load({ silent: true })
    if (ACCEPTED_RUN_NOW_STATUSES.has(run.status)) {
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
    message.error(error.message || '立即运行失败')
  } finally {
    activeActionId.value = ''
  }
}

function remove(job) {
  Modal.confirm({
    title: '删除定时任务？',
    content: '删除只会停止未来触发，不会删除已经产生的 AgentRun。',
    okText: '删除',
    cancelText: '取消',
    okType: 'danger',
    async onOk() {
      const removed = await runAction(
        job,
        () => scheduledAgentApi.remove(job.id),
        '删除定时任务失败'
      )
      if (removed !== null) await closeDetail()
    }
  })
}

async function openSession(run) {
  if (!run.session_available || !run.thread_id) return
  if (!(await flushAutoSave())) return
  await router.push({ name: 'AgentCompWithThreadId', params: { thread_id: run.thread_id } })
}

watch([searchQuery, statusFilter], () => {
  if (!selectedJob.value) return
  if (!filteredJobs.value.some((job) => job.id === selectedJob.value.id)) void closeDetail()
})

onMounted(async () => {
  if (!agentStore.isInitialized) await agentStore.initialize()
  await load()
})

onBeforeRouteLeave(() => flushAutoSave())
</script>

<template>
  <div class="scheduled-view">
    <AgentManageHeader
      v-model:search="searchQuery"
      :title="title"
      search-label="搜索已安排任务"
      refresh-label="刷新定时任务"
      create-label="新建任务"
      :loading="loading"
      :saving="saving"
      @refresh="load()"
      @create="openCreate"
    />

    <AgentManageSplit
      list-label="定时任务列表"
      :expanded="Boolean(selectedJob)"
      :hide-list="creatingDraft"
    >
      <a-alert v-if="listError" class="list-alert" type="error" show-icon :message="listError">
        <template #action><a-button size="small" @click="load()">重新加载</a-button></template>
      </a-alert>

      <template v-else>
        <AgentManageFilters
          v-model="statusFilter"
          :options="filterOptions"
          class="schedule-filters"
          aria-label="任务状态筛选"
        />

        <div v-if="loading" role="status" aria-label="正在加载定时任务">
          <div v-if="selectedJob" class="task-list">
            <span v-for="index in 3" :key="index" class="task-skeleton-row"></span>
          </div>
          <ExtensionCardGrid v-else :min-width="320">
            <span v-for="index in 3" :key="index" class="task-skeleton-card"></span>
          </ExtensionCardGrid>
        </div>

        <ExtensionCardGrid v-else-if="!selectedJob && filteredJobs.length" :min-width="320">
          <InfoCard
            v-for="job in filteredJobs"
            :key="job.id"
            :title="job.name"
            :description="job.prompt"
            :default-icon="CalendarClock"
            :status="{
              label: statusLabels[scheduleStatus(job)],
              level: scheduleStatus(job) === 'active' ? 'success' : 'info',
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
                下次执行 {{ (job.next_run_at_local || job.next_run_at).slice(0, 16).replace('T', ' ') }}{{ job.next_run_at_local ? '' : ' UTC' }}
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
          <strong>{{ jobs.length ? '没有匹配的任务' : '还没有定时任务' }}</strong>
          <span>{{ jobs.length ? '调整搜索或筛选条件。' : '使用右上角的新建任务开始。' }}</span>
        </div>
      </template>
      <template #detail>
        <Transition name="detail-slide">
          <section v-if="detailOpen" class="detail-pane manage-split-detail" :class="{ 'draft-pane': creatingDraft }" aria-label="定时任务详情">
            <header class="detail-toolbar">
              <span class="task-status" :class="{ inactive: selectedStatus !== 'active' }">
                {{ selectedJob ? statusLabels[selectedStatus] : '新任务' }}
              </span>
              <div class="detail-actions">
                <template v-if="selectedJob">
                  <button
                    type="button"
                    :disabled="Boolean(activeActionId)"
                    @click="runNow(selectedJob)"
                  >
                    <Zap :size="15" aria-hidden="true" />
                    立即运行
                  </button>
                  <button
                    v-if="selectedStatus !== 'ended'"
                    type="button"
                    :disabled="Boolean(activeActionId)"
                    @click="toggle(selectedJob)"
                  >
                    <Pause v-if="selectedStatus === 'active'" :size="15" aria-hidden="true" />
                    <Play v-else :size="15" aria-hidden="true" />
                    {{ selectedStatus === 'active' ? '暂停' : '恢复' }}
                  </button>
                  <button
                    type="button"
                    class="icon-button danger"
                    aria-label="删除任务"
                    :disabled="Boolean(activeActionId)"
                    @click="remove(selectedJob)"
                  >
                    <Trash2 :size="15" aria-hidden="true" />
                  </button>
                </template>
                <button
                  type="button"
                  class="icon-button"
                  aria-label="关闭任务详情"
                  @click="closeDetail"
                >
                  <X :size="17" aria-hidden="true" />
                </button>
              </div>
            </header>

            <ScheduledAgentEditor
              :job="selectedJob"
              :agents="availableAgents"
              :saving="saving"
              :save-state="saveState"
              :error="editorError"
              @change="queueAutoSave"
            />

            <ScheduledAgentHistory
              v-if="selectedJob"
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

.schedule-filters {
  position: sticky;
  z-index: 1;
  top: 0;
}

.task-card-schedule,
.task-card-next-run {
  color: var(--gray-600);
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
  padding: 8px 12px;
  gap: 4px;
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
    font-weight: 550;
  }

  small {
    color: var(--gray-400);
    font-size: 12px;
    font-variant-numeric: tabular-nums;
  }
}

.task-state {
  color: var(--gray-400);
  font-size: 11px;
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
  min-height: 240px;
  color: var(--gray-400);
  place-content: center;
  justify-items: center;
  gap: 5px;

  strong {
    color: var(--gray-700);
    font-size: 14px;
  }

  span {
    font-size: 12px;
  }
}

.detail-pane {
  flex: 1;
  min-width: 0;
  min-height: 0;
  overflow-y: auto;
  background: var(--gray-0);
}

.draft-pane {
  max-width: 920px;
  margin-inline: auto;
}

.detail-toolbar {
  display: flex;
  min-height: 48px;
  padding: 0 16px 0 22px;
  align-items: center;
  justify-content: space-between;
  gap: 12px;
}

.task-status {
  color: var(--color-success-700);
  font-size: 12px;

  &.inactive {
    color: var(--gray-500);
  }
}

.detail-actions {
  display: flex;
  align-items: center;
  gap: 4px;

  button {
    display: inline-flex;
    height: 30px;
    padding: 0 8px;
    border: 1px solid transparent;
    border-radius: 5px;
    background: transparent;
    color: var(--gray-700);
    font: inherit;
    font-size: 12px;
    cursor: pointer;
    align-items: center;
    justify-content: center;
    gap: 4px;

    svg {
      flex: none;
    }

    &:hover:not(:disabled) {
      background: var(--gray-50);
      color: var(--gray-1000);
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
    width: 30px;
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
  .detail-toolbar {
    padding-inline: 12px;
  }

  .detail-actions button:not(.icon-button) {
    width: 30px;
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

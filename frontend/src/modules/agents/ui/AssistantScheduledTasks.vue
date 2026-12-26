<script setup>
import { computed, onMounted, ref } from 'vue'
import { CalendarClock, RefreshCw } from '@lucide/vue'
import { message } from 'ant-design-vue'

import { scheduledAgentApi } from '@/apis/scheduled_agent_api'
import { describeScheduledJob, scheduleStatus } from '../model/scheduleFrequency'

const jobs = ref([])
const loading = ref(false)
const error = ref('')
const busyId = ref('')
const statusLabels = { active: '已开启', paused: '已暂停', ended: '已结束' }
const summary = computed(() => Object.entries(statusLabels).map(([status, label]) => ({
  label, count: jobs.value.filter(job => scheduleStatus(job) === status).length
})).filter(group => group.count))

async function load() {
  loading.value = true
  error.value = ''
  try {
    const result = await scheduledAgentApi.list()
    jobs.value = result.jobs.filter(job => job.is_assistant === true)
  } catch (cause) {
    error.value = cause?.message || '加载助理计划任务失败'
  } finally {
    loading.value = false
  }
}

/** 开关跟随服务端回执，更新期间避免刷新覆盖刚保存的状态。 */
async function toggle(job) {
  if (loading.value || busyId.value || scheduleStatus(job) === 'ended') return
  busyId.value = job.id
  try {
    const saved = await scheduledAgentApi.update(job.id, { enabled: !job.enabled })
    jobs.value = jobs.value.map(item => item.id === saved.id ? saved : item)
  } catch (cause) {
    message.error(cause?.message || '更新计划任务状态失败')
  } finally {
    busyId.value = ''
  }
}

onMounted(load)
</script>

<template>
  <section class="assistant-scheduled-tasks" aria-label="助理计划任务" :aria-busy="loading">
    <header>
      <span v-for="group in summary" :key="group.label">{{ group.label }} {{ group.count }}</span>
      <button type="button" class="lucide-icon-btn" :disabled="loading || !!busyId" aria-label="刷新计划任务" title="刷新计划任务" @click="load">
        <RefreshCw :size="15" :class="{ 'yuxi-rotate': loading }" aria-hidden="true" />
      </button>
    </header>
    <p v-if="error" class="panel-message" role="alert">{{ error }}</p>
    <div v-if="!jobs.length && loading" class="panel-message" role="status">正在加载计划任务…</div>
    <div v-else-if="!jobs.length && !error" class="panel-message" role="status">
      <CalendarClock :size="20" aria-hidden="true" />
      <span>暂无助理计划任务</span>
    </div>
    <ul v-if="jobs.length">
      <li v-for="job in jobs" :key="job.id">
        <div class="task-copy">
          <span class="task-name" :title="job.name">{{ job.name }}</span>
          <span>{{ describeScheduledJob(job) }}</span>
          <span class="task-prompt" :title="job.prompt">{{ job.prompt }}</span>
        </div>
        <span v-if="scheduleStatus(job) === 'ended'" class="task-ended">已结束</span>
        <a-switch
          v-else
          :checked="job.enabled"
          :aria-label="job.name"
          :title="job.enabled ? '停用计划任务' : '启用计划任务'"
          :loading="busyId === job.id"
          :disabled="loading || !!busyId"
          @change="toggle(job)"
        />
      </li>
    </ul>
  </section>
</template>

<style scoped>
.assistant-scheduled-tasks { display: flex; flex-direction: column; width: min(100%, 840px); min-height: 100%; margin-inline: auto; padding: 0 16px; color: var(--color-text-secondary); font-size: 12px; }
header, li { display: flex; align-items: center; gap: 12px; }
header { position: sticky; top: 0; z-index: 1; min-height: 49px; background: var(--bg-page); border-bottom: 1px solid var(--border-surface); font-variant-numeric: tabular-nums; }
header button { display: grid; place-items: center; width: 32px; height: 32px; margin-inline-start: auto; padding: 0; border: 0; border-radius: var(--radius-control); background: transparent; color: inherit; cursor: pointer; }
header button:hover:not(:disabled) { background: var(--gray-100); color: var(--color-text); }
header button:disabled { opacity: .55; cursor: default; }
header button:focus-visible { outline: 2px solid var(--main-color); }
.panel-message { display: grid; justify-items: center; gap: 8px; padding: 32px 0; margin: 0; font-size: 13px; }
.panel-message[role='alert'] { color: var(--color-error-700); }
ul { padding: 0; margin: 0; list-style: none; }
li { justify-content: space-between; padding: 14px 0; }
li + li { border-top: 1px solid var(--border-surface); }
.task-copy { display: grid; grid-template-columns: minmax(0, 1fr); min-width: 0; gap: 3px; line-height: 18px; overflow-wrap: anywhere; }
.task-name { display: -webkit-box; -webkit-line-clamp: 2; -webkit-box-orient: vertical; overflow: hidden; color: var(--color-text); font-size: 14px; line-height: 21px; }
.task-prompt { white-space: nowrap; overflow: hidden; text-overflow: ellipsis; }
.task-ended, li :deep(.ant-switch) { flex: none; }
</style>
